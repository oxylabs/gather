"""Multi-source entities: exact-key observations, fuzzy candidate groups (P3), merge policies (P3), coverage matrix.

Exact keys come from dataset.yaml `entity.keys`, e.g. [gtin, [brand, mpn], canonical_url]: the first key a
record fills completely becomes its entity_id. Fuzzy candidates are proposals only; nothing merges silently."""
from __future__ import annotations

import json
import re
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

from dsb import run as R
from dsb import spec as S
from dsb.workspace import atomic_write, atomic_write_json, now_iso

POLICIES = ("prefer", "latest", "min", "max", "keep_all", "union", "vote")
FUZZY_THRESHOLD = 0.88
MAX_BLOCK = 2000  # pairwise comparisons per blocking key stay bounded
TRACKING_PARAMS = {"gclid", "fbclid", "msclkid", "yclid", "igshid", "mc_cid", "mc_eid"}  # plus utm_*


def _norm_value(field: str, value) -> str | None:
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, (dict, list)):
        return None
    s = str(value).strip()
    f = field.lower()
    if f in ("gtin", "ean", "upc", "isbn") or f.startswith(("gtin", "ean")):
        digits = re.sub(r"\D", "", s)
        return digits.lstrip("0") or None
    if "url" in f:
        p = urlparse(s)
        if not p.hostname:
            return s.lower()
        host = p.hostname.lower().removeprefix("www.")
        # The query can be the identity (product.php?id=7); only tracking parameters are noise.
        query = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                       if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS)
        return f"{host}{p.path.rstrip('/')}" + (f"?{urlencode(query)}" if query else "")
    return re.sub(r"\s+", " ", s).lower()


def entity_id(record: dict, keys: list) -> str | None:
    """The first key (a field name, or a list of fields) that the record fills completely."""
    for key in keys or []:
        parts = key if isinstance(key, list) else [key]
        vals = [_norm_value(p, record.get(p)) for p in parts]
        if all(vals):
            return "+".join(parts) + ":" + "|".join(vals)
    return None


def _entity_keys(ws, ds: str) -> list:
    spec = S.load_dataset(ws, ds)
    return list((spec.entity or {}).get("keys") or [])


def _obs_path(ws, run_id: str) -> Path:
    return R.runs_dir(ws) / run_id / "observations.jsonl"


def observations(ws, ds: str, run_id: str) -> Path:
    """Write runs/<id>/observations.jsonl: every record QA did not quarantine, plus `entity_id` (None when no key is
    filled). Re-run it after the quarantine changes: `merge` and `candidates` reuse the file."""
    from dsb import qa  # lazy: qa imports this module

    keys = _entity_keys(ws, ds)
    quar = qa.quarantined(ws, run_id)
    lines = []
    for rec in R.iter_records(ws, run_id):
        if rec.get("_url") in quar:  # soft-404 and blocked pages must not become entities
            continue
        lines.append(json.dumps({"entity_id": entity_id(rec, keys), **rec}, ensure_ascii=False, default=str) + "\n")
    path = _obs_path(ws, run_id)
    atomic_write(path, "".join(lines))
    return path


def _load_obs(ws, ds: str, run_id: str) -> list[dict]:
    path = _obs_path(ws, run_id)
    if not path.is_file():
        observations(ws, ds, run_id)
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _data_fields(obs: dict) -> list[str]:
    return [k for k in obs if not k.startswith("_") and k != "entity_id"]


def observation_stats(ws, ds: str, run_id: str) -> dict:
    """Groups per key, records without any key, multi-source groups and conflicting values per field."""
    obs = _load_obs(ws, ds, run_id)
    groups: dict[str, list[dict]] = {}
    for o in obs:
        if o.get("entity_id"):
            groups.setdefault(o["entity_id"], []).append(o)
    by_key = Counter(eid.split(":", 1)[0] for eid in groups)
    conflicts = Counter()
    for members in groups.values():
        if len(members) < 2:
            continue
        for f in {f for m in members for f in _data_fields(m)}:
            vals = {json.dumps(m.get(f), sort_keys=True, default=str) for m in members if m.get(f) not in (None, "", [])}
            if len(vals) > 1:
                conflicts[f] += 1
    return {"records": len(obs), "with_key": sum(1 for o in obs if o.get("entity_id")),
            "without_key": sum(1 for o in obs if not o.get("entity_id")), "entities": len(groups),
            "multi_source": sum(1 for m in groups.values() if len({x.get("_source") for x in m}) > 1),
            "groups_by_key": dict(by_key), "conflicts": dict(conflicts.most_common()),
            "path": str(_obs_path(ws, run_id))}


def _title(o: dict) -> str:
    title = o.get("title") or o.get("name") or o.get("product_name") or ""
    brand = o.get("brand") or ""
    return re.sub(r"\s+", " ", f"{brand} {title}".lower()).strip()


def candidates(ws, ds: str, run_id: str, threshold: float = FUZZY_THRESHOLD) -> list[dict]:
    """Fuzzy groups across sources (difflib ratio on normalised brand + title) for the user to confirm.
    Only entities seen in a single source are compared; exact-key groups are already merged."""
    obs = _load_obs(ws, ds, run_id)
    ents: dict[str, dict] = {}
    for i, o in enumerate(obs):
        eid = o.get("entity_id") or f"obs:{o.get('_source')}:{i}"
        e = ents.setdefault(eid, {"entity_id": eid, "sources": set(), "title": _title(o), "url": o.get("_url")})
        e["sources"].add(o.get("_source"))
        e["title"] = e["title"] or _title(o)
    singles = [e for e in ents.values() if len(e["sources"]) == 1 and e["title"]]
    blocks: dict[str, list[dict]] = {}
    for e in singles:
        blocks.setdefault(e["title"].split()[0], []).append(e)
    parent = {e["entity_id"]: e["entity_id"] for e in singles}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    best: dict[tuple, float] = {}
    for block in blocks.values():
        block = block[:MAX_BLOCK]
        for i, a in enumerate(block):
            for b in block[i + 1:]:
                if a["sources"] == b["sources"]:
                    continue
                r = SequenceMatcher(None, a["title"], b["title"]).ratio()
                if r >= threshold:
                    ra, rb = find(a["entity_id"]), find(b["entity_id"])
                    if ra != rb:
                        parent[rb] = ra
                    best[(a["entity_id"], b["entity_id"])] = r
    groups: dict[str, list[dict]] = {}
    for e in singles:
        groups.setdefault(find(e["entity_id"]), []).append(e)
    out = []
    for root, members in groups.items():
        if len(members) < 2:
            continue
        ids = {m["entity_id"] for m in members}
        scores = [s for (a, b), s in best.items() if a in ids and b in ids]
        out.append({"candidate_id": f"cand:{len(out) + 1}", "score": round(min(scores), 3),
                    "members": [{"entity_id": m["entity_id"], "source": next(iter(m["sources"])),
                                 "title": m["title"], "url": m["url"]} for m in members]})
    atomic_write_json(R.runs_dir(ws) / run_id / "candidates.json", out)
    return out


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _resolve(policy: dict, members: list[dict], field: str, source_order: list[str]):
    """Apply one policy to the observations of one entity."""
    vals = [(m.get("_source"), m.get("_fetched_at") or "", m.get(field)) for m in members]
    present = [(s, t, v) for s, t, v in vals if v not in (None, "", [])]
    name = policy.get("policy", "prefer")
    if not present:
        return [] if name in ("keep_all", "union") else None
    if name == "prefer":
        order = ([policy["prefer"]] if isinstance(policy.get("prefer"), str) else list(policy.get("prefer") or [])) \
            + source_order
        return min(present, key=lambda x: order.index(x[0]) if x[0] in order else len(order))[2]
    if name == "latest":
        return max(present, key=lambda x: x[1])[2]
    if name in ("min", "max"):
        nums = [(n, v) for _, _, v in present if (n := _num(v)) is not None]
        if not nums:
            return present[0][2]
        return (min if name == "min" else max)(nums, key=lambda x: x[0])[1]
    if name == "keep_all":
        return [{"source": s, "value": v} for s, _, v in present]
    if name == "union":
        out, seen = [], set()
        for _, _, v in present:
            for x in v if isinstance(v, list) else [v]:
                k = json.dumps(x, sort_keys=True, default=str)
                if k not in seen:
                    seen.add(k)
                    out.append(x)
        return out
    if name == "vote":
        counts = Counter(json.dumps(v, sort_keys=True, default=str) for _, _, v in present)
        top = max(counts.values())
        for s in source_order + [p[0] for p in present]:  # ties go to the preferred source
            for src, _, v in present:
                if src == s and counts[json.dumps(v, sort_keys=True, default=str)] == top:
                    return v
    raise ValueError(f"unknown merge policy {name!r}; expected one of {POLICIES}")


def _policy(policies: dict, field: str) -> dict:
    p = (policies or {}).get(field, (policies or {}).get("*", "prefer"))
    p = {"policy": p} if isinstance(p, str) else dict(p)
    if p.get("policy", "prefer") not in POLICIES:
        raise ValueError(f"{field}: unknown merge policy {p.get('policy')!r}; expected one of {POLICIES}")
    return p


def merge(ws, ds: str, run_id: str, policies: dict | None = None, merges: list[list[str]] | None = None) -> Path:
    """Write runs/<id>/entities.jsonl. policies: {field | '*': 'min' | {policy, prefer}} (default prefer, in
    dataset source order). merges: confirmed candidate groups (lists of entity ids) to unify first."""
    obs = _load_obs(ws, ds, run_id)
    source_order = list(S.load_dataset(ws, ds).sources)
    alias = {}
    for group in merges or []:
        for eid in group[1:]:
            alias[eid] = group[0]
    groups: dict[str, list[dict]] = {}
    for i, o in enumerate(obs):
        eid = o.get("entity_id") or f"obs:{o.get('_source')}:{i}"
        groups.setdefault(alias.get(eid, eid), []).append(o)
    lines = []
    for eid, members in groups.items():
        fields = list(dict.fromkeys(f for m in members for f in _data_fields(m)))
        ent = {"entity_id": eid, "_sources": sorted({m.get("_source") for m in members}),
               "_observations": len(members), "_urls": [m.get("_url") for m in members]}
        for f in fields:
            ent[f] = _resolve(_policy(policies, f), members, f, source_order)
        lines.append(json.dumps(ent, ensure_ascii=False, default=str) + "\n")
    path = R.runs_dir(ws) / run_id / "entities.jsonl"
    atomic_write(path, "".join(lines))
    atomic_write_json(path.with_name("merge_policies.json"), {"policies": policies or {}, "merges": merges or [],
                                                              "at": now_iso()})
    return path


def coverage_matrix(ws, ds: str, run_id: str, policies: dict | None = None, max_conflicts: int = 50) -> dict:
    """Field x source fill rates and value conflicts: the coverage-matrix artifact's #data shape."""
    from dsb.report import build

    rep = build(ws, ds, run_id)
    obs = _load_obs(ws, ds, run_id)
    groups: dict[str, list[dict]] = {}
    for o in obs:
        if o.get("entity_id"):
            groups.setdefault(o["entity_id"], []).append(o)
    conflicts = []
    for eid, members in groups.items():
        if len({m.get("_source") for m in members}) < 2 or len(conflicts) >= max_conflicts:
            continue
        for f in rep["fields"]:
            vals = {m.get("_source"): m.get(f) for m in members if m.get(f) not in (None, "", [])}
            if len({json.dumps(v, sort_keys=True, default=str) for v in vals.values()}) > 1:
                conflicts.append({"field": f, "entity_id": eid, "values": vals})
                if len(conflicts) >= max_conflicts:
                    break
    return {"dataset": ds, "run_id": run_id, "sources": [s["name"] for s in rep["sources"]], "fields": rep["fields"],
            "fill": rep["coverage"], "conflicts": conflicts,
            "merge": {f: {"policy": "prefer", "prefer": None, **_policy(policies, f)} for f in rep["fields"]}}
