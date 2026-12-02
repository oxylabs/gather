"""In-run quality control (QA.md section 2): baseline, checkpoints, sampling, cross-validation support,
quarantine and fixture promotion.

Everything here is deterministic and free: it reads the records and raw pages a run already stored. The loop around
it (run skill, qa-analyst, sample-extractor) decides what to do; the engine measures, quarantines duplicates and
blocked pages by itself, and refuses what only the user may decide (QA.md section 4: approved values here, geo/locale
/domains in run.continue_run). Records are never deleted: quarantine is a side file, re-parsing keeps old versions.

Run files (runs/<id>/qa/): checkpoints.jsonl, actions.jsonl, quarantine.jsonl (an event log: last event per URL
wins), samples/<hash>.md (what `sample` hands to the extractor agents).
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import gzip
import hashlib
import json
import os
import random
import statistics
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

import jsonschema

from dsb import crawl, fetch
from dsb import html as H
from dsb import merge as M
from dsb import run as R
from dsb.parser import expected as exp
from dsb.parser import schema_prep
from dsb.parser.validate import values_match
from dsb.workspace import atomic_write, atomic_write_json, now_iso

MODES = ("auto", "checks", "off")
AUTO_QA = "auto-qa"  # reviewer name of everything the engine writes on its own authority
DUP_REASON = "identical content across distinct URLs"
COPY_REASON = "duplicate page: the same content as another URL of this run (one copy kept)"
OFF_REASON = "URL does not match the plan's item pattern "
JUNK_FILL = 0.5  # identical pages filling under half the fields a normal page fills are soft-404 or block pages
DEFAULTS = {"mode": "auto", "first_check": 50, "every_pct": 10, "allowance_pct": 10, "pause_grace_s": 30}
# Pause thresholds (QA.md section 2); limits.qa.thresholds overrides single keys. Not in the spec: off_target_pause,
# and the *_n floors (min_n, mad_min_n, vocab_min_n, constant_base_n) that keep tiny runs and tiny baselines from
# tripping the checks (a unique ratio over 6 baseline values says little: 2 distinct values of 6 look "unique").
THRESHOLDS = {
    "fill_drop": 0.2, "fill_floor": 0.5,
    "constant_share": 0.9, "constant_min_n": 30, "constant_unique": 0.3, "constant_base_n": 10,
    "outlier_warn": 0.05, "outlier_pause": 0.2, "band": 10.0, "mad_k": 6.0,
    "vocab_unseen": 0.2, "schema_invalid": 0.05,
    "dup_warn": 0.02, "content_quarantine": 0.05, "content_pause": 0.2,
    "off_target": 0.05, "off_target_pause": 0.2,
    "min_n": 5, "mad_min_n": 10, "vocab_min_n": 5,
}


class QaError(R.RunError):
    pass


# ---------------------------------------------------------------------------- config and small helpers


def config(limits: dict | None) -> dict:
    """limits.qa -> {mode, first_check, every_pct, allowance_pct, pause_grace_s, thresholds}; a bare string is the
    mode."""
    q = (limits or {}).get("qa")
    q = {"mode": q} if isinstance(q, str) else dict(q or {})
    cfg = {**DEFAULTS, **{k: v for k, v in q.items() if k != "thresholds"},
           "thresholds": {**THRESHOLDS, **(q.get("thresholds") or {})}}
    if cfg["mode"] not in MODES:
        raise R.RunError(f"limits.qa.mode must be one of {', '.join(MODES)} (got {cfg['mode']!r})")
    for key in ("first_check", "every_pct", "allowance_pct", "pause_grace_s"):
        v = cfg[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or (key == "every_pct" and not 0 < v <= 100):
            raise R.RunError(f"limits.qa.{key} must be a number{' in (0, 100]' if key == 'every_pct' else ' >= 0'}")
    return cfg


def _qd(ws, run_id: str) -> Path:
    return R.run_dir(ws, run_id) / "qa"  # run_dir also validates the id


def _append(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)  # one write: appenders never interleave
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _read(path: Path) -> list[dict]:
    out = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue  # torn last line
            if isinstance(d, dict):
                out.append(d)
    return out


def _urls(urls) -> list[str]:
    if isinstance(urls, str):
        urls = [urls]
    return list(dict.fromkeys(u.strip() for u in urls or [] if isinstance(u, str) and u.strip()))


def _data(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if not k.startswith("_")}


def _sig(rec: dict) -> str:
    """Content identity: the non-provenance values, minus values that merely echo the record's own URL (a parser
    that stores canonical_url=<page url> would otherwise make every soft-404 page look different)."""
    url = rec.get("_url")
    data = {k: v for k, v in _data(rec).items() if v != url}
    return json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)


def _sigh(sig: str) -> str:
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16]


def _templates(ws, run_id: str) -> set[str]:
    """Content signatures of the soft-404/block templates this run quarantined. They outlive an unquarantine, so a
    page of the same template that finishes later (or is fetched again and is still blocked) is caught at once."""
    return {e["sig"] for e in _read(_qd(ws, run_id) / "templates.jsonl") if "sig" in e}


def entity_keys(ws, ds: str) -> list:
    from dsb import spec as S

    try:
        return list((S.load_dataset(ws, ds).entity or {}).get("keys") or [])
    except Exception:  # an unreadable dataset.yaml must not stop QA or an export: URL-level identity still works
        return []


def dedupe_key(rec: dict, keys: list) -> tuple:
    """What makes two records repeats of each other: the same content under the same entity key when the record
    fills one, else under the same page URL (so a listing page's distinct records never collapse). Records of one
    key whose content differs are not repeats: the key is coarser than a record (one per colour under [brand,
    name]), and merging them is lab.entities' decision, never a silent dedupe. Always per source."""
    eid = M.entity_id(rec, keys)
    return (rec.get("_source"), eid, _sig(rec)) if eid else (rec.get("_source"), "url", rec.get("_url"), _sig(rec))


def _collisions(recs, keys: list) -> dict:
    """{(source, entity id): distinct contents} for the keys that more than one distinct record shares."""
    contents: dict[tuple, set] = {}
    for r in recs:
        if eid := M.entity_id(r, keys):
            contents.setdefault((r.get("_source"), eid), set()).add(_sig(r))
    return {k: v for k, v in contents.items() if len(v) > 1}


def _filled(rec: dict, props) -> int:
    """Schema fields the record fills, not counting values that only echo its own URL."""
    url = rec.get("_url")
    return sum(1 for f in props if not schema_prep.is_empty(v := rec.get(f)) and v != url)


def _page_sig(rows: list[dict]) -> str:
    """Content identity of a page: its record's signature (all of them, for a listing page)."""
    return _sig(rows[0]) if len(rows) == 1 else json.dumps(sorted(_sig(r) for r in rows), ensure_ascii=False)


def _quantile(sorted_vals: list[float], q: float) -> float:
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _norm(v) -> str:
    return " ".join(str(v).split()).casefold()


def _schema(rd: Path) -> tuple[dict, dict | None]:
    """(properties, prepared schema) of the run's snapshot schema; ({}, None) when it has none."""
    path = rd / "snapshot" / "schema.json"
    try:
        raw = schema_prep.normalize_envelope(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}, None
    return raw.get("properties") or {}, schema_prep.prepare(raw)


def _live_records(ws, run_id: str, src: str, quar: dict | None = None) -> list[dict]:
    quar = quarantined(ws, run_id) if quar is None else quar
    return [r for r in R.iter_records(ws, run_id, [src]) if r.get("_url") not in quar]


# ---------------------------------------------------------------------------- baseline


def _field_stats(rows: list[dict], fields: list[str]) -> dict:
    out = {}
    for f in fields:
        filled = [v for v in (r.get(f) for r in rows) if not schema_prep.is_empty(v)]
        st = {"fill": round(len(filled) / len(rows), 4) if rows else None, "n": len(filled), "numeric": None,
              "length": None, "vocab": None, "unique_ratio": None}
        nums = sorted(float(v) for v in filled if _is_num(v))
        if nums:
            med = statistics.median(nums)
            st["numeric"] = {"n": len(nums), "q01": _quantile(nums, 0.01), "q50": med, "q99": _quantile(nums, 0.99),
                             "mad": statistics.median(abs(x - med) for x in nums)}
        lens = sorted(len(v) for v in filled if isinstance(v, str))
        if lens:
            st["length"] = {"q01": _quantile(lens, 0.01), "q50": statistics.median(lens), "q99": _quantile(lens, 0.99)}
        if filled:
            enc = {json.dumps(v, sort_keys=True, ensure_ascii=False, default=str): v for v in filled}
            st["unique_ratio"] = round(len(enc) / len(filled), 4)
            # categories only: numbers repeat in small samples too, and the outlier check covers them
            if len(enc) <= 20 and all(isinstance(v, (str, bool)) for v in enc.values()):
                st["vocab"] = sorted(enc.values(), key=str)
        out[f] = st
    return out


def baseline(ws, ds: str, src: str) -> dict:
    """What healthy values look like, pooled from the approved expected files and the latest completed sample (test)
    run's records; parser/eval.json fill rates fill in fields neither of them covers. Per field: fill, n (filled
    values), numeric {n, q01, q50, q99, mad}, length {q01, q50, q99}, vocab (<= 20 distinct scalars) and
    unique_ratio (distinct / filled)."""
    sd = ws.source_dir(ds, src)
    fx = sd / "fixtures"
    rows, used = [], {}
    stems = [item["stem"] for item in exp.list_at(fx)] if fx.is_dir() else []
    if stems and not ws.is_stale(ds, src, "expected"):
        rows += [d for stem in stems if isinstance(d := exp.load_at(fx, stem), dict)]
        used["expected"] = len(rows)
    for meta in R.run_metas(ws, ds):  # newest first
        if meta.get("status") == "completed" and R.is_sample(meta) and src in (meta.get("sources") or []):
            sample = [_data(r) for r in _live_records(ws, meta["run_id"], src)]
            if sample:
                rows += sample
                used["sample_run"] = {"run_id": meta["run_id"], "records": len(sample)}
                break
    try:
        props = list(schema_prep.load_schema_at(ws.dataset_dir(ds)).get("properties") or {})
    except (OSError, ValueError):
        props = sorted({k for r in rows for k in r})
    fields = _field_stats(rows, props)
    try:
        fills = json.loads((sd / "parser" / "eval.json").read_text(encoding="utf-8")).get("fill_rates") or {}
    except (OSError, ValueError, AttributeError):
        fills = {}
    for f, rate in fills.items():
        if _is_num(rate) and (f not in fields or fields[f]["fill"] is None):
            fields[f] = {**(fields.get(f) or _field_stats([], [f])[f]), "fill": round(float(rate), 4)}
            used["eval"] = True
    return {"n": len(rows), "sources": used, "fields": fields}


# ---------------------------------------------------------------------------- quarantine, actions


def quarantined(ws, run_id: str) -> dict:
    """{url: {reason, at, source}} of the currently quarantined URLs (the log's last event per URL wins)."""
    cur: dict[str, dict] = {}
    for e in _read(_qd(ws, run_id) / "quarantine.jsonl"):
        if e.get("action") == "unquarantine":
            cur.pop(e.get("url"), None)
        elif isinstance(e.get("url"), str):
            cur[e["url"]] = {"reason": e.get("reason"), "at": e.get("at"), "source": e.get("source")}
    return cur


def quarantine(ws, run_id: str, urls, reason: str, *, source: str | None = None) -> dict:
    """Exclude URLs' records from checkpoints, reports and exports (default). The records stay in out/."""
    urls = _urls(urls)
    if not urls:
        raise QaError("quarantine needs at least one URL")
    if not isinstance(reason, str) or not reason.strip():
        raise QaError("quarantine needs a reason")
    already = quarantined(ws, run_id)
    new = [u for u in urls if u not in already]
    at = now_iso()
    for u in new:
        _append(_qd(ws, run_id) / "quarantine.jsonl", {"action": "quarantine", "url": u, "reason": reason.strip(),
                                                       "source": source, "at": at})
    if new:
        log_action(ws, run_id, {"kind": "quarantine", "urls": len(new), "reason": reason.strip(), "source": source})
    return {"quarantined": len(new), "total": len(already) + len(new)}


def unquarantine(ws, run_id: str, urls) -> dict:
    urls = _urls(urls)
    already = quarantined(ws, run_id)
    gone = [u for u in urls if u in already]
    for u in gone:
        _append(_qd(ws, run_id) / "quarantine.jsonl", {"action": "unquarantine", "url": u, "at": now_iso()})
    if gone:
        log_action(ws, run_id, {"kind": "unquarantine", "urls": len(gone)})
    return {"unquarantined": len(gone), "total": len(already) - len(gone)}


def log_action(ws, run_id: str, action) -> dict:
    """Append a decision (a dict with at least `kind`, or a plain string) to qa/actions.jsonl."""
    entry = {"at": now_iso(), **(action if isinstance(action, dict) else {"kind": "note", "note": str(action)})}
    _append(_qd(ws, run_id) / "actions.jsonl", entry)
    return entry


def actions(ws, run_id: str, n: int | None = None) -> list[dict]:
    acts = _read(_qd(ws, run_id) / "actions.jsonl")
    return acts[-n:] if n else acts


def checkpoints(ws, run_id: str) -> list[dict]:
    return _read(_qd(ws, run_id) / "checkpoints.jsonl")


# ---------------------------------------------------------------------------- checkpoint


def _path_query(url: str) -> str:
    p = urlparse(url)
    return p.path + (f"?{p.query}" if p.query else "")


def _band(nb: dict, factor: float) -> tuple[float, float]:
    lo = nb["q01"] / factor if nb["q01"] >= 0 else nb["q01"] * factor
    hi = nb["q99"] * factor if nb["q99"] >= 0 else nb["q99"] / factor
    return lo, hi


def _sweep(ws, run_id: str, src: str, meta: dict, th: dict, flag, base: dict | None = None, *,
           rejudged: bool = False) -> tuple[list[dict], int, int]:
    """Quarantine what must not stay in a dataset. Returns (the records left, n before, how many URLs it quarantined).

    Pages with identical content under several URLs (every record of the pages equal):
    - a soft-404 or block page when it fills under JUNK_FILL of the fields a normal page of the source fills (the
      baseline, else the median of the source's other pages): every copy goes once they pass content_quarantine,
      and a page of a template quarantined before goes at once, however few there are;
    - otherwise one real page under several URLs (?sku=, tracking or category variants): the first copy stays and
      the others go as duplicates, so the data is kept once and never lost;
    - one entity under several URLs (a single shared entity key) is the export dedupe's business: left alone.
    URLs the approved plan's item pattern does not match go too, unless the pattern misses a fixture URL (written too
    narrowly from the explore samples: not trusted) or the page fills like a normal one (a real item under an
    unforeseen URL: flagged and kept). Off-target quarantines made under another pattern are lifted first, so a
    fixed plan takes effect in a running or paused run; so are soft-404 quarantines of pages that read like normal
    ones (made by an older rule), which the copy rule then re-judges."""
    ds = meta["dataset"]
    keys = entity_keys(ws, ds)
    props = list(_schema(R.runs_dir(ws) / run_id)[0])
    sd = ws.source_dir(ds, src)
    site = meta.get("snapshot", {}).get(src, {}).get("kind", "site") == "site"
    rx = crawl._target_regex(crawl._load_plan(sd)) if site else None
    try:  # pages a human approved as items (auto-qa included)
        fixture_urls = list(fetch.load_url_map(sd)) if rx else []
    except (OSError, ValueError):
        fixture_urls = []
    missed = [u for u in fixture_urls if not rx.search(_path_query(u))]
    trusted = rx if rx and not missed else None
    stale = [u for u, q in quarantined(ws, run_id).items() if q.get("source") == src and
             (q.get("reason") or "").startswith(OFF_REASON) and (trusted is None or q["reason"] != OFF_REASON + rx.pattern)]
    if stale:
        unquarantine(ws, run_id, stale)
    recs = _live_records(ws, run_id, src)
    n = len(recs)
    out: dict[str, str] = {}  # URL -> why
    pages: dict[str, list[dict]] = {}
    for r in recs:
        pages.setdefault(r["_url"], []).append(r)
    fill = {u: max(_filled(r, props) for r in rows) for u, rows in pages.items()}

    def share(urls) -> float:  # of the records
        return sum(len(pages[u]) for u in urls) / n

    known = _templates(ws, run_id)
    groups: dict[str, list[str]] = {}  # page content -> its URLs, in the order they were stored
    for u, rows in pages.items():
        groups.setdefault(_page_sig(rows), []).append(u)
    base = base if base is not None else baseline(ws, ds, src)
    rates = [st["fill"] for f, st in base["fields"].items() if f in props and st.get("fill") is not None]
    unique = [fill[g[0]] for sig, g in groups.items() if len(g) == 1 and _sigh(sig) not in known]
    ref = sum(rates) if rates else statistics.median(unique) if len(unique) >= th["min_n"] else None
    if ref is not None and not rejudged:
        # soft-404 quarantines of pages that read like normal ones were made by the old rule that took every
        # identical page for a block page (whole products vanished): lift them, and the copy rule keeps one
        quar = quarantined(ws, run_id)
        old: dict[str, list[dict]] = {}
        for r in R.iter_records(ws, run_id, [src]):
            q = quar.get(r.get("_url"))
            if q and q.get("source") == src and (q.get("reason") or "").startswith(DUP_REASON):
                old.setdefault(r["_url"], []).append(r)
        if lift := [u for u, rows in old.items() if max(_filled(r, props) for r in rows) >= ref * JUNK_FILL]:
            unquarantine(ws, run_id, lift)
            return _sweep(ws, run_id, src, meta, th, flag, base, rejudged=True)
    late: list[str] = []  # pages of a template quarantined before: at once, however few, unless they read like items
    for sig, g in list(groups.items()):
        if known and _sigh(sig) in known and (ref is None or all(fill[u] < ref * JUNK_FILL for u in g)):
            late += g
            del groups[sig]
    junk, copies = [], []
    for g in groups.values():
        eids = {M.entity_id(r, keys) for u in g for r in pages[u]}
        if len(g) < 2 or (len(eids) == 1 and None not in eids):
            continue
        if ref is not None and fill[g[0]] < ref * JUNK_FILL:
            junk += g
        else:
            copies += g[1:]
    fresh = junk if n and share(junk) > th["content_quarantine"] else []
    if late or fresh:
        urls = late + fresh
        out.update(dict.fromkeys(urls, DUP_REASON + " (soft-404 or block page)"))
        for h, u in {_sigh(_page_sig(pages[u])): u for u in fresh}.items():
            _append(_qd(ws, run_id) / "templates.jsonl", {"sig": h, "example": u, "at": now_iso()})
        flag("duplicate_content", None, share(urls), th["content_quarantine"],
             "pause" if share(fresh) > th["content_pause"] else "warn", urls, action="quarantined", count=len(urls))
    if copies:
        out.update(dict.fromkeys(copies, COPY_REASON))
        # without a reference fill a block page cannot be told from a real one: many copies are the loop's to judge
        flag("duplicate_pages", None, share(copies), th["content_pause"],
             "pause" if ref is None and share(copies) > th["content_pause"] else "warn", copies,
             action="quarantined the copies, one kept per page", count=len(copies))
    if missed:
        flag("off_target", None, len(missed) / len(fixture_urls), 0, "warn", missed, pattern=rx.pattern,
             action="not applied: the plan's item pattern misses fixture URLs, fix url_patterns in explore/plan.json")
    if trusted and n:
        off = [u for u in pages if u not in out and not trusted.search(_path_query(u))]
        kept = [u for u in off if ref is not None and fill[u] >= ref * JUNK_FILL]
        bad = [u for u in off if u not in kept]
        if share(off) > th["off_target"]:
            out.update(dict.fromkeys(bad, OFF_REASON + trusted.pattern))
            flag("off_target", None, share(off), th["off_target"],
                 "pause" if share(bad) > th["off_target_pause"] else "warn", bad + kept, pattern=trusted.pattern,
                 action="quarantined" if bad else "kept: they fill like items, so the item pattern may be too narrow",
                 count=len(bad), kept=len(kept))
    for reason in dict.fromkeys(out.values()):
        quarantine(ws, run_id, [u for u, why in out.items() if why == reason], reason, source=src)
    return [r for r in recs if r["_url"] not in out], n, len(out)


def settle(ws, run_id: str, src: str) -> int:
    """The quarantining part of a checkpoint alone, without logging a checkpoint: run when a QA pause is final, so
    the pages that finished after the verdict are quarantined before anyone reads the quarantine list."""
    meta = R.load_run(ws, run_id)
    return _sweep(ws, run_id, src, meta, config(meta.get("limits"))["thresholds"], lambda *a, **k: None)[2]


def checkpoint(ws, run_id: str, src: str, *, final: bool = False) -> dict:
    """Run every check over the source's records so far (quarantined ones excluded) and log the result.

    Returns {n, status: ok|warn|pause, flags, cross_validate, ...}. Each flag is {check, field, value, threshold,
    severity: warn|pause, urls: [<= 10]}. Records of identical-content groups and off-target URLs are quarantined
    right here (flag.action == "quarantined"). In auto mode the first checkpoint of a source asks for
    cross-validation when raw pages are kept. A pause flag the run skill already judged genuine (continue_run without remediation) is
    downgraded to a warning (flag.acknowledged)."""
    meta = R.load_run(ws, run_id)
    ds, rd = meta["dataset"], R.runs_dir(ws) / run_id
    cfg = config(meta.get("limits"))
    th = cfg["thresholds"]
    first = not any(c.get("source") == src and not c.get("final") for c in checkpoints(ws, run_id))
    ack = set((meta.get("qa") or {}).get("ack") or [])
    flags: list[dict] = []

    def flag(check, field, value, threshold, severity, urls, **extra):
        if severity == "pause" and f"{check}:{field or ''}" in ack:
            severity, extra = "warn", {**extra, "acknowledged": True}
        flags.append({"check": check, "field": field, "value": round(value, 4) if isinstance(value, float) else value,
                      "threshold": round(threshold, 4) if isinstance(threshold, float) else threshold,
                      "severity": severity, "urls": list(dict.fromkeys(urls))[:10], **extra})

    keys = entity_keys(ws, ds)
    full_base = baseline(ws, ds, src)
    recs, n, n_out = _sweep(ws, run_id, src, meta, th, flag, full_base)
    m = len(recs)

    if m:
        # 3. repeats of one record (export dedupes, so only a warning), and entity keys shared by records that
        # differ: the key is coarser than a record (one per colour under [brand, name]); export keeps them all
        seen: set[tuple] = set()
        dups = []
        for r in recs:
            k = dedupe_key(r, keys)
            if k in seen:
                dups.append(r["_url"])
            seen.add(k)
        if len(dups) / m > th["dup_warn"]:
            flag("duplicate_keys", None, len(dups) / m, th["dup_warn"], "warn", dups, action="export dedupes")
        if coll := _collisions(recs, keys):
            hit = [r["_url"] for r in recs if (r.get("_source"), M.entity_id(r, keys)) in coll]
            if len(hit) / m > th["dup_warn"]:
                flag("key_collision", None, len(hit) / m, th["dup_warn"], "warn", hit, keys=len(coll),
                     entity_keys=keys, action="export keeps them all: widen entity.keys, or merge them in the map stage")

        props, prepared = _schema(rd)
        base = full_base["fields"]
        for f in props:
            b = base.get(f) or {}
            filled = [(r, r.get(f)) for r in recs if not schema_prep.is_empty(r.get(f))]
            fill = len(filled) / m
            # 4. fill drop
            if m >= th["min_n"] and b.get("fill") is not None and b["fill"] >= th["fill_floor"] \
                    and fill < b["fill"] - th["fill_drop"]:
                flag("fill_drop", f, fill, b["fill"] - th["fill_drop"], "pause",
                     [r["_url"] for r in recs if schema_prep.is_empty(r.get(f))])
            # 5. one value on (nearly) every record of a field that normally varies
            if filled and m >= th["constant_min_n"] and b.get("n", 0) >= th["constant_base_n"] \
                    and (b.get("unique_ratio") or 0) > th["constant_unique"]:
                top, count = Counter(json.dumps(v, sort_keys=True, default=str) for _, v in filled).most_common(1)[0]
                if count / m >= th["constant_share"]:
                    flag("constant_value", f, count / m, th["constant_share"], "pause",
                         [r["_url"] for r, v in filled if json.dumps(v, sort_keys=True, default=str) == top])
            # 6. numeric outliers: outside [q01 / band, q99 * band], or beyond k MADs once the baseline is big enough
            nums = [(r, v) for r, v in filled if _is_num(v)]
            nb = b.get("numeric")
            if nb and len(nums) >= th["min_n"]:
                lo, hi = _band(nb, th["band"])
                mad_ok = nb["n"] >= th["mad_min_n"] and nb["mad"] > 0
                bad = [r["_url"] for r, v in nums
                       if not lo <= v <= hi or (mad_ok and abs(v - nb["q50"]) > th["mad_k"] * nb["mad"])]
                share = len(bad) / len(nums)
                if share > th["outlier_warn"]:
                    pause = share > th["outlier_pause"]
                    flag("numeric_outliers", f, share, th["outlier_pause" if pause else "outlier_warn"],
                         "pause" if pause else "warn", bad)
            # 7. vocabulary drift: a small, repeating vocabulary suddenly shows values it never had
            vocab = b.get("vocab")
            if vocab and (b.get("unique_ratio") or 1) <= 0.5 and b["n"] >= th["vocab_min_n"] and m >= th["min_n"]:
                known = {_norm(v) for v in vocab}
                scal = [(r, v) for r, v in filled if isinstance(v, (str, int, float, bool))]
                unseen = [r["_url"] for r, v in scal if _norm(v) not in known]
                if scal and len(unseen) / len(scal) > th["vocab_unseen"]:
                    flag("vocabulary_drift", f, len(unseen) / len(scal), th["vocab_unseen"], "pause", unseen)
        # 8. schema violations (against the schema as the run's snapshot has it)
        if prepared:
            validator = jsonschema.Draft7Validator(prepared)
            bad = [r["_url"] for r in recs if not validator.is_valid(_data(r))]
            if len(bad) / m > th["schema_invalid"]:
                flag("schema_invalid", None, len(bad) / m, th["schema_invalid"], "pause", bad)

    status = "pause" if any(f["severity"] == "pause" for f in flags) else "warn" if flags else "ok"
    cp = {"source": src, "n": n, "status": status, "flags": flags, "quarantined": n_out, "final": final,
          "cross_validate": cfg["mode"] == "auto" and first and not final
                            and (meta.get("limits") or {}).get("keep_raw", True), "at": now_iso()}
    _append(_qd(ws, run_id) / "checkpoints.jsonl", cp)
    return cp


# ---------------------------------------------------------------------------- sampling and cross-validation


def _raw_text(rd: Path, name: str | None) -> str | None:
    path = rd / "raw" / name if name else None
    return gzip.decompress(path.read_bytes()).decode("utf-8", "replace") if path and path.is_file() else None


def _page_md(rd: Path, kind: str, url: str, body: str) -> tuple[Path, Path | None]:
    """The stored page the way a fixture's page_N.md has it (source_url header + html.extractor_markdown), so the
    sample-extractor agent reads what it reads during the build; for site pages also the raw HTML beside it, for
    the values markdown drops (sizes or a variant map in data-* attributes). (md path, html path or None)."""
    stem = rd / "qa" / "samples" / hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    html_path = None
    if kind == "site":
        text = H.extractor_markdown(body)
        html_path = stem.with_suffix(".html")
        atomic_write(html_path, body)
    else:  # target/serp sources store the parsed target JSON
        text = "```json\n" + json.dumps(json.loads(body), indent=2, ensure_ascii=False) + "\n```\n"
    atomic_write(stem.with_suffix(".md"), f"source_url: {url}\n\n{text}")
    return stem.with_suffix(".md").resolve(), html_path.resolve() if html_path else None


def sample(ws, run_id: str, src: str, k: int = 5, seed=None, urls=None) -> list:
    """k random ok records (seed makes the pick repeatable), or the given URLs. Each item: {url, values,
    page_md_path and page_html_path (absolute; None without a stored raw page, no HTML for target sources),
    extractor_version}. A URL with several records (listing pages) shows the first one."""
    meta = R.load_run(ws, run_id)
    if src not in meta["sources"]:
        raise QaError(f"run {run_id} has no source {src!r}")
    rd, kind = R.runs_dir(ws) / run_id, meta["snapshot"][src]["kind"]
    quar = quarantined(ws, run_id)
    first: dict[str, dict] = {}
    for r in R.iter_records(ws, run_id, [src]):
        first.setdefault(r.get("_url"), r)
    con = R.connect_done(ws, rd / "done.sqlite")
    try:
        raw = {u: name for u, name in con.execute("SELECT url, raw FROM items WHERE source=? AND status='ok'", (src,))}
    finally:
        con.close()
    if urls:
        chosen = _urls(urls)
    else:
        pool = sorted(u for u in first if u not in quar and raw.get(u))
        chosen = random.Random(seed).sample(pool, min(max(int(k), 0), len(pool)))
    out = []
    for u in chosen:
        body = _raw_text(rd, raw.get(u))
        rec = first.get(u)
        md, html_path = _page_md(rd, kind, u, body) if body is not None else (None, None)
        out.append({"url": u, "values": _data(rec) if rec else None, "page_md_path": str(md) if md else None,
                    "page_html_path": str(html_path) if html_path else None,
                    "extractor_version": rec.get("_extractor_version") if rec else None})
    return out


def _clip(v):
    return v[:200] + "…" if isinstance(v, str) and len(v) > 200 else v  # results stay small (the MCP tools cap at 8k)


def compare(ws, ds: str, src: str, sampled: list, extracted: dict) -> dict:
    """Per-field agreement between the sampled records and an independent extraction ({url: values}). Lenient like
    validate_field (whitespace, 0.5% numbers, longer arrays). Only values the extractor found are compared: a value it
    found that the record lacks disagrees, and a field it left empty where the record has a value is counted in
    not_compared (it could not read it there, e.g. data in HTML attributes): unverified, never an agreement.
    Returns {per_field: {field: rate over the compared pages}, not_compared: {field: pages}, disagreements:
    [{url, field, record, extracted}], compared}."""
    try:
        fields = list(schema_prep.load_schema_at(ws.dataset_dir(ds)).get("properties") or {})
    except (OSError, ValueError):
        fields = sorted({k for s in sampled for k in (s.get("values") or {})})
    agree, total, unread, bad, pages = Counter(), Counter(), Counter(), [], 0
    for s in sampled:
        want = extracted.get(s["url"])
        if not isinstance(want, dict) or s.get("values") is None:
            continue
        pages += 1
        for f in fields:
            if schema_prep.is_empty(want.get(f)):
                unread[f] += not schema_prep.is_empty(s["values"].get(f))
                continue
            total[f] += 1
            if values_match(want.get(f), s["values"].get(f)):
                agree[f] += 1
            else:
                bad.append({"url": s["url"], "field": f, "record": s["values"].get(f), "extracted": want.get(f)})
    return {"per_field": {f: round(agree[f] / total[f], 3) for f in fields if total[f]}, "compared": pages,
            "not_compared": {f: unread[f] for f in fields if unread[f]},
            "disagreements": [{**d, "record": _clip(d["record"]), "extracted": _clip(d["extracted"])} for d in bad[:50]]}


# ---------------------------------------------------------------------------- promote


def auto_qa_stems(ws, ds: str, src: str) -> list[str]:
    """Fixture stems whose expected file the engine wrote (the latest log entry per stem says auto-qa): status
    lists them as 'review recommended'. Everything else in fixtures/ counts as human-approved."""
    fx = ws.source_dir(ds, src) / "fixtures"
    last = {e.get("stem"): e.get("by") for e in _read(fx / "expected_log.jsonl")}
    return sorted((s for s, by in last.items() if by == AUTO_QA and exp.expected_path(fx, s).exists()),
                  key=lambda s: int(s.split("_")[1]))


@contextlib.contextmanager
def _fixtures_lock(fx: Path):
    """The same flock fetch._source_lock holds, so a concurrent fixture fetch cannot hand out our stem."""
    fx.mkdir(parents=True, exist_ok=True)
    with open(fx / ".lock", "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def promote(ws, ds: str, src: str, run_id: str, urls, expected: dict) -> list[str]:
    """Turn evidence pages of a run into fixtures: the stored page becomes fixtures/page_N (in the variant the run
    fetched), `expected[url]` its expected file (reviewer auto-qa), and the expected approval is re-recorded as
    auto-qa with the current hashes. A URL that is already a fixture keeps its stem; its expected file is only
    rewritten when the engine wrote it. Refuses (FundamentalChange) values that contradict an expected file a human
    approved, and refuses before writing anything. Returns the stems in URL order."""
    meta = R.load_run(ws, run_id)
    if meta.get("dataset") != ds or src not in meta["sources"]:
        raise QaError(f"run {run_id} is not a run of {ds}/{src}")
    snap = meta["snapshot"][src]
    if snap["kind"] != "site":
        raise QaError("promote works on site sources (target/serp sources have no HTML fixtures)")
    urls = _urls(urls)
    if not urls:
        raise QaError("promote needs at least one URL")
    if missing := [u for u in urls if not isinstance(expected.get(u), dict)]:
        raise QaError(f"expected values (an object per URL) missing for: {missing}")
    sd = ws.source_dir(ds, src)
    fx, rd = sd / "fixtures", R.runs_dir(ws) / run_id
    schema = schema_prep.load_dataset_schema(sd)
    prepared = schema_prep.prepare(schema)
    errors = {}
    for u in urls:
        probe = copy.deepcopy(expected[u])
        try:
            schema_prep.fill_missing(prepared, probe)
        except TypeError as e:
            errors[u] = [str(e)]
            continue
        if errs := schema_prep.data_errors(probe, prepared):
            errors[u] = [f"{e['field']}: {e['message']}" for e in errs]
    if errors:
        raise QaError(f"expected values do not fit the schema: {errors}")

    url_map = fetch.load_url_map(sd)
    auto = set(auto_qa_stems(ws, ds, src))
    con = R.connect_done(ws, rd / "done.sqlite")
    try:
        items = {u: (raw, fetched) for u, raw, fetched in con.execute(
            "SELECT url, raw, fetched_at FROM items WHERE source=? AND status='ok'", (src,))}
    finally:
        con.close()
    plan, conflicts = [], []
    for u in urls:
        entry = url_map.get(u) if isinstance(url_map.get(u), dict) else None
        stem = (entry or {}).get("page_stem")
        if stem and exp.expected_path(fx, stem).exists() and stem not in auto:
            approved = exp.load_at(fx, stem) or {}  # human-approved: no contradicting values, and never rewritten
            conflicts += [{"url": u, "stem": stem, "field": f, "approved": approved.get(f), "proposed": v}
                          for f, v in expected[u].items()
                          if not schema_prep.is_empty(v) and not schema_prep.is_empty(approved.get(f))
                          and not values_match(approved[f], v)]
            plan.append((u, stem, False))
            continue
        if not stem and not (items.get(u) or (None,))[0]:
            raise QaError(f"run {run_id} kept no raw page for {u}; only pages of ok items can be promoted")
        plan.append((u, stem, True))
    if conflicts:
        raise R.FundamentalChange(
            "refused: the proposed values contradict expected data a human approved "
            f"({len(conflicts)} field(s), e.g. {conflicts[0]}). Changing approved data is the user's decision "
            "(QA.md section 4): stop and ask them with AskUserQuestion.", conflicts)

    rendered = bool(snap["profile"].get("render"))
    stems, wrote = [], False
    with _fixtures_lock(fx):
        url_map = fetch.load_url_map(sd)
        nxt = max(fetch._taken_stem_numbers(fx, url_map), default=0)
        for u, stem, write in plan:
            if write:
                if not stem:
                    nxt += 1
                    stem = f"page_{nxt}"
                    raw_name, fetched_at = items[u]
                    body = _raw_text(rd, raw_name)
                    if body is None:
                        raise QaError(f"raw page of {u} is missing in run {run_id}")
                    atomic_write(fx / f"{stem}{'_rendered' if rendered else ''}.html.gz",
                                 gzip.compress(body.encode("utf-8"), mtime=0))
                    atomic_write(fx / f"{stem}.md", f"source_url: {u}\n\n{H.extractor_markdown(body)}")
                    url_map[u] = {"page_stem": stem, "has_raw": not rendered, "has_rendered": rendered,
                                  "fetched_at": fetched_at, "profile": {"provider": "webapi", **snap["profile"]},
                                  "variant": "rendered" if rendered else "raw", "origin": AUTO_QA, "run_id": run_id}
                    atomic_write_json(fx / "url_map.json", url_map)
                res = exp.save_at(fx, schema, stem, expected[u], AUTO_QA)
                if not res["ok"]:  # prevalidated above: only a concurrent schema edit gets here
                    raise QaError(f"expected data for {u} was rejected: {res['errors']}")
                wrote = True
            stems.append(stem)
    if wrote:  # nothing new: a human's approval stays theirs
        ws.record_approval(ds, src, "expected", AUTO_QA)
    log_action(ws, run_id, {"kind": "promote", "source": src, "urls": len(urls), "stems": stems})
    return stems


# ---------------------------------------------------------------------------- summary


def select(ws, run_id: str, *, include_quarantined: bool = False, dedupe: bool = True) -> dict:
    """What an export keeps: {skip: positions (iter_records order) to leave out, quarantined_excluded,
    duplicates_removed, key_collisions}. Dedupe removes repeats (dedupe_key: the same content under one entity key,
    else under one URL) and keeps the latest. key_collisions {keys, records, examples} counts the entity keys
    shared by records that differ: they are all kept."""
    meta = R.load_run(ws, run_id)
    quar = {} if include_quarantined else quarantined(ws, run_id)
    keys = entity_keys(ws, meta["dataset"])
    skip, best, n_quar, kept = set(), {}, 0, []
    for pos, rec in enumerate(R.iter_records(ws, run_id)):
        if rec.get("_url") in quar:
            skip.add(pos)
            n_quar += 1
            continue
        kept.append(rec)
        if dedupe:
            k, stamp = dedupe_key(rec, keys), (rec.get("_fetched_at") or "", pos)
            if k in best and best[k][0] > stamp:
                skip.add(pos)
            else:
                if k in best:
                    skip.add(best[k][1])
                best[k] = (stamp, pos)
    coll = _collisions(kept, keys)
    return {"skip": skip, "quarantined_excluded": n_quar, "duplicates_removed": len(skip) - n_quar,
            "key_collisions": {"keys": len(coll), "records": sum(len(v) for v in coll.values()),
                               "examples": [k[1] for k in list(coll)[:5]]}}


def summary(ws, run_id: str) -> dict:
    """Checks, actions, quarantine, dedupe, promoted fixtures and remediation spend of a run, for run.json.qa and
    the end-of-run report. `state` is what the status line shows: ok | warn | paused (progress.json adds
    "fixing" while a repair waits for its first checkpoint, and "off")."""
    meta = R.load_run(ws, run_id)
    cfg = config(meta.get("limits"))
    q = meta.get("qa") or {}
    cps, acts = checkpoints(ws, run_id), actions(ws, run_id)
    checks: dict[str, dict] = {}
    for c in cps:
        for f in c.get("flags", []):
            by = checks.setdefault(f["check"], {"warn": 0, "pause": 0})
            by[f["severity"]] += 1
    last = {}
    for c in cps:  # latest checkpoint per source, final ones kept apart
        last[(c["source"], bool(c.get("final")))] = c

    def brief(c):
        return {"n": c["n"], "status": c["status"],
                "flags": [f"{f['check']}:{f['field']}" if f.get("field") else f["check"] for f in c["flags"]]}

    quar = quarantined(ws, run_id)
    sel = select(ws, run_id, include_quarantined=True)
    try:
        allowance = R.qa_allowance(ws, run_id)
    except (KeyError, OSError, ValueError, R.RunError):  # a run written by hand has no snapshot to price
        allowance = None
    promoted = [{"source": a.get("source"), "stems": a.get("stems")} for a in acts if a.get("kind") == "promote"]
    verdicts = [last.get((s, True)) or last.get((s, False)) for s in meta["sources"]]  # the final one, if the run got there
    # signs that discovery stopped early (run.check_discovery): the records may be fine but some are missing
    disc = {s: [f["check"] for f in d["checks"]] for s, d in (meta.get("discovery") or {}).items() if d.get("checks")}
    state = "paused" if meta.get("status") == "paused" else \
        "warn" if any(c and c["status"] != "ok" for c in verdicts) or disc else "ok"
    return {"mode": cfg["mode"], "state": state, "checkpoints": len(cps),
            "pauses": sum(1 for a in acts if a.get("kind") == "pause"),
            "checks": checks, "last": {s: brief(c) for (s, fin), c in last.items() if not fin},
            "final": {s: brief(c) for (s, fin), c in last.items() if fin},
            "actions": dict(Counter(a.get("kind") for a in acts)), "quarantined": len(quar),
            "quarantine_reasons": dict(Counter(v["reason"] for v in quar.values())),
            "deduplicated": sel["duplicates_removed"], "key_collisions": sel["key_collisions"], "promoted": promoted,
            "review_recommended": {s: stems for s in meta["sources"]
                                   if (stems := auto_qa_stems(ws, meta["dataset"], s))},
            "remediation_spend": q.get("spend", 0), "allowance": allowance, "discovery": disc}
