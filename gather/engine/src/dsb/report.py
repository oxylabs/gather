"""Run reports: counts, field coverage, null rates, URL quality, failures by reason, samples (md | json | html).

The json shape is the run-report artifact's #data contract (templates/artifacts/run-report.html) plus extras."""
from __future__ import annotations

import json
from pathlib import Path

from dsb import qa as Q
from dsb import run as R
from dsb.parser import schema_prep
from dsb.parser.coverage import score

GOOD, WEAK = 0.8, 0.5  # field fill-rate thresholds
URL_GOOD, URL_WEAK = 0.9, 0.7  # share of a URL's fields that are filled
SAMPLES = 3
CELL = 160


def _empty(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


def _truncate(v):
    if isinstance(v, str):
        return v if len(v) <= CELL else v[:CELL] + "…"
    if isinstance(v, list):
        shown = [_truncate(x) for x in v[:3]]
        return shown + [f"… showing 3 of {len(v)}"] if len(v) > 3 else shown
    if isinstance(v, dict):
        return {k: _truncate(x) for k, x in v.items()}
    return v


def _schema(ws, ds: str, rd: Path) -> dict:
    path = rd / "snapshot" / "schema.json"
    if not path.is_file():
        path = ws.dataset_dir(ds) / "schema.json"
    try:
        return schema_prep.normalize_envelope(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def build(ws, ds: str, run_id: str | None = None) -> dict:
    """The report data for a run (default: the dataset's latest run)."""
    if run_id is None:
        latest = R.latest_run(ws, ds)
        if latest is None:
            raise R.RunError(f"dataset {ds} has no runs yet")
        run_id = latest["run_id"]
    meta = R.load_run(ws, run_id)
    rd = R.runs_dir(ws) / run_id
    quar = Q.quarantined(ws, run_id)  # the report describes the deliverable: quarantined records are not counted
    props = (_schema(ws, ds, rd).get("properties") or {})
    fields = list(props)
    con = R.connect_done(ws, rd / "done.sqlite") if (rd / "done.sqlite").is_file() else None
    items = {}
    errors = []
    if con:
        for src, status, n in con.execute("SELECT source, status, COUNT(*) FROM items GROUP BY source, status"):
            items.setdefault(src, {"ok": 0, "failed": 0})["ok" if status == "ok" else "failed"] += n
        for src, stage, reason, n, url, err in con.execute(
                "SELECT source, stage, reason, COUNT(*), MIN(url), MIN(error) FROM items WHERE status='failed' "
                "GROUP BY source, stage, reason ORDER BY COUNT(*) DESC"):
            errors.append({"source": src, "stage": stage, "reason": reason, "count": n, "example_url": url,
                           "example_error": (err or "")[:200]})
        con.close()

    progress = {}
    if (rd / "progress.json").is_file():
        progress = json.loads((rd / "progress.json").read_text(encoding="utf-8"))
    sources, coverage, null_rates, url_quality, samples = [], {}, {}, {}, []
    total_records = 0
    for src in meta["sources"]:
        sums = {f: 0.0 for f in fields}
        nulls = {f: 0 for f in fields}
        per_url: dict[str, list[float]] = {}
        n = 0
        for rec in R.iter_records(ws, run_id, [src]):
            if rec.get("_url") in quar:
                continue
            n += 1
            data = {k: v for k, v in rec.items() if not k.startswith("_")}
            filled = 0
            for f in fields:
                s = score(props[f], data.get(f))
                sums[f] += s
                nulls[f] += _empty(data.get(f))
                filled += s
            if fields:
                per_url.setdefault(rec.get("_url"), []).append(filled / len(fields))
            if len(samples) < SAMPLES:
                samples.append(_truncate(rec))
        total_records += n
        c = items.get(src, {"ok": 0, "failed": 0})
        disc = (meta.get("discovery") or {}).get(src) or {}
        found = ((progress.get("sources") or {}).get(src) or {}).get("discovered")
        exp = (disc.get("expected") or {}).get("count")
        sources.append({"name": src, "urls": c["ok"] + c["failed"], "ok": c["ok"], "records": n, "failed": c["failed"],
                        "schema_violations": (meta.get("schema_violations") or {}).get(src, 0),
                        "discovered": found, "dropped": disc.get("dropped"), "expected": exp,
                        "expected_from": (disc.get("expected") or {}).get("from"),
                        "discovery_coverage": round((found + (disc.get("dropped") or 0)) / exp, 3)
                        if exp and found is not None else None,
                        "chains": (disc.get("chains") or {}).get("by_reason"),
                        "warnings": [f["detail"] for f in disc.get("checks") or []]})
        coverage[src] = {f: round(sums[f] / n, 3) for f in fields} if n else {}
        null_rates[src] = {f: round(nulls[f] / n, 3) for f in fields} if n else {}
        url_fill = sorted(((u, sum(v) / len(v)) for u, v in per_url.items()), key=lambda x: x[1])
        url_quality[src] = {"good": sum(1 for _, x in url_fill if x >= URL_GOOD),
                            "weak": sum(1 for _, x in url_fill if URL_WEAK <= x < URL_GOOD),
                            "bad": sum(1 for _, x in url_fill if x < URL_WEAK),
                            "worst": [{"url": u, "fill": round(x, 3)} for u, x in url_fill[:3]]}
    totals = {"urls": sum(s["urls"] for s in sources), "records": total_records,
              "failed": sum(s["failed"] for s in sources)}
    return {"dataset": ds, "run_id": run_id, "status": meta.get("status"), "finished_at": meta.get("finished_at"),
            "started_at": meta.get("started_at"), "reason": meta.get("reason"),
            "failure_stage": meta.get("failure_stage"), "totals": totals, "sources": sources, "fields": fields,
            "coverage": coverage, "null_rates": null_rates, "url_quality": url_quality, "errors": errors,
            "samples": samples, "discovery": meta.get("discovery"), "eta_seconds": progress.get("eta_seconds"),
            "qa": Q.summary(ws, run_id), "pause": meta.get("pause"),
            "thresholds": {"field": {"good": GOOD, "weak": WEAK}, "url": {"good": URL_GOOD, "weak": URL_WEAK}}}


def _grade(x: float) -> str:
    return "good" if x >= GOOD else ("weak" if x >= WEAK else "bad")


def to_markdown(d: dict) -> str:
    t = d["totals"]
    lines = [f"# Run {d['run_id']} ({d['dataset']})", "",
             f"Status: **{d['status']}**" + (f" ({d['reason']})" if d.get("reason") else "") +
             f". URLs {t['urls']}, records {t['records']}, failed {t['failed']}.", "",
             "| source | URLs | ok | records | failed | schema violations |", "|---|---|---|---|---|---|"]
    lines += [f"| {s['name']} | {s['urls']} | {s['ok']} | {s['records']} | {s['failed']} | {s['schema_violations']} |"
              for s in d["sources"]]
    srcs = [s["name"] for s in d["sources"]]
    if d["fields"]:
        lines += ["", "## Field coverage (fill rate; good >= 0.8, weak >= 0.5)", "",
                  "| field | " + " | ".join(srcs) + " |", "|---|" + "---|" * len(srcs)]
        for f in d["fields"]:
            cells = []
            for s in srcs:
                x = d["coverage"].get(s, {}).get(f)
                cells.append("-" if x is None else f"{x:.2f} {_grade(x)} (null {d['null_rates'][s][f]:.2f})")
            lines.append(f"| {f} | " + " | ".join(cells) + " |")
        lines += ["", "## URLs (share of fields filled; good >= 0.9, weak >= 0.7)", ""]
        for s in srcs:
            q = d["url_quality"].get(s) or {}
            worst = ", ".join(f"{w['url']} ({w['fill']:.2f})" for w in q.get("worst", []))
            lines.append(f"- {s}: good {q.get('good', 0)}, weak {q.get('weak', 0)}, bad {q.get('bad', 0)}"
                         + (f"; worst: {worst}" if worst else ""))
    lines += _discovery_lines(d)
    lines += _qa_lines(d.get("qa") or {})
    if d["errors"]:
        lines += ["", "## Failures", "", "| source | stage | reason | count | example |", "|---|---|---|---|---|"]
        lines += [f"| {e['source']} | {e['stage']} | {e['reason']} | {e['count']} | {e['example_url']} |"
                  for e in d["errors"][:15]]
    for src, disc in (d.get("discovery") or {}).items():
        if disc.get("error") and not disc.get("done"):  # an error beside done=True is left over from an earlier session
            lines.append(f"\nDiscovery {src}: {disc['error']}")
        for loop in disc.get("pagination_loops") or []:
            lines.append(f"\nDiscovery {src}: the listing from {loop['entry']} stopped at {loop['url']} (page "
                         f"{loop['page']}): it repeated items already listed, though it still links a next page")
    if d["samples"]:
        lines += ["", f"## Samples (first {len(d['samples'])})", "", "```json"]
        lines += [json.dumps(s, ensure_ascii=False, default=str) for s in d["samples"]]
        lines.append("```")
    return "\n".join(lines) + "\n"


def _discovery_lines(d: dict) -> list[str]:
    """Discovered URLs per source next to what the site says it has, why the listing chains ended, and warnings that
    discovery stopped early (it ended normally, so nothing else in the run says so)."""
    srcs = [s for s in d["sources"] if s.get("expected") or s.get("chains") or s.get("warnings")]
    if not srcs:
        return []

    def n(v):
        return "-" if v is None else f"{v:,}"

    lines = ["", "## Discovery", "", "| source | discovered | dropped | site total | coverage | chains ended by |",
             "|---|---|---|---|---|---|"]
    for s in srcs:
        cov = s.get("discovery_coverage")
        chains = ", ".join(f"{k} {v}" for k, v in sorted((s.get("chains") or {}).items(), key=lambda kv: -kv[1]))
        lines.append(f"| {s['name']} | {n(s.get('discovered'))} | {n(s.get('dropped'))} | {n(s.get('expected'))} | "
                     f"{'-' if cov is None else f'{cov:.0%}'} | {chains or '-'} |")
    for s in srcs:
        lines += [f"- **{s['name']}**: {w}" for w in s.get("warnings") or []]
    if any(s.get("warnings") for s in srcs):
        lines.append("- A warned source may be incomplete although the run completed: check the listing on the site, "
                     "fix discovery in /gather:crawler, and run that source again.")
    return lines


def _qa_lines(qa: dict) -> list[str]:
    """The quality-control section: what the engine checked and did on its own, and what the user should review."""
    if not (qa.get("checks") or qa.get("quarantined") or qa.get("actions") or qa.get("review_recommended")
            or qa.get("discovery")
            or qa.get("remediation_spend") or qa.get("state") not in (None, "ok")):
        return []  # checkpoints that all passed are not worth a section
    lines = ["", "## Quality control", "",
             f"State **{qa.get('state')}**: {qa.get('checkpoints', 0)} checkpoints, {qa.get('pauses', 0)} pauses, "
             f"{qa.get('quarantined', 0)} records quarantined, {qa.get('deduplicated', 0)} duplicates "
             f"(removed at export)."]
    for check, n in (qa.get("checks") or {}).items():
        lines.append(f"- {check}: {n['pause']} pause, {n['warn']} warn")
    for reason, n in (qa.get("quarantine_reasons") or {}).items():
        lines.append(f"- quarantined ({n}): {reason}")
    if (kc := qa.get("key_collisions") or {}).get("keys"):
        lines.append(f"- {kc['keys']} entity keys are shared by {kc['records']} records that differ (e.g. "
                     f"{', '.join(kc.get('examples') or [])}): the export keeps them all. The key is coarser than a "
                     "record: widen entity.keys in dataset.yaml, or merge them in /gather:map")
    for src, checks in (qa.get("discovery") or {}).items():
        lines.append(f"- discovery {src}: {', '.join(checks)} (see Discovery)")
    for src, cp in (qa.get("final") or {}).items():
        if cp["status"] != "ok":
            lines.append(f"- final checkpoint {src}: {cp['status']} ({', '.join(cp['flags'])})")
    for src, stems in (qa.get("review_recommended") or {}).items():
        lines.append(f"- {src}: fixtures written by auto-qa, review recommended: {', '.join(stems)}")
    if qa.get("actions"):
        lines.append("- actions: " + ", ".join(f"{k} x{n}" for k, n in qa["actions"].items()))
    return lines


def _script_json(obj) -> str:
    """JSON for a <script type="application/json"> island. Page-derived strings can hold "</script>" or "<!--"
    (which swallows the closing tag), so no raw <, > or & may remain; JSON.parse turns the escapes back."""
    return (json.dumps(obj, ensure_ascii=False, default=str)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def to_html(d: dict, out: Path) -> Path:
    """Fill the run-report artifact template's #data block; a local file the user opens in a browser."""
    from dsb.crawl import templates_dir

    tmpl = (templates_dir() / "artifacts" / "run-report.html").read_text(encoding="utf-8")
    placeholder = '{"__placeholder__": true}'
    if placeholder not in tmpl:
        raise RuntimeError("run-report.html has no #data placeholder")
    out.write_text(tmpl.replace(placeholder, _script_json(d), 1), encoding="utf-8")
    return out


def samples_review(ws, ds: str, fmt: str = "md"):
    """Before any run: the expected data per source for human review (the review board's local fallback).
    html fills templates/artifacts/review-board.html (read-only without db) per source and returns the paths."""
    from dsb.crawl import templates_dir
    from dsb.parser import expected as exp

    props = schema_prep.load_schema_at(ws.dataset_dir(ds)).get("properties") or {}
    fields = [{"name": k, "type": v.get("type"), "description": v.get("description")} for k, v in props.items()]
    boards = []
    src_root = ws.dataset_dir(ds) / "sources"
    for sd in sorted(p for p in src_root.iterdir() if p.is_dir()) if src_root.is_dir() else []:
        fx = sd / "fixtures"
        urls = exp.stem_urls(fx) if fx.is_dir() else {}
        samples = [{"stem": i["stem"], "url": urls.get(i["stem"]), "screenshot": None, "data": exp.load_at(fx, i["stem"])}
                   for i in (exp.list_at(fx) if fx.is_dir() else [])]
        if samples:
            boards.append({"dataset": ds, "source": sd.name, "fields": fields, "samples": samples})
    if not boards:
        raise R.RunError(f"dataset {ds} has no runs and no expected data to review yet")
    if fmt == "json":
        return json.dumps(boards, ensure_ascii=False, indent=2, default=str)
    if fmt == "md":
        names = [f["name"] for f in fields]
        lines = [f"# {ds}: expected data for review", ""]
        for b in boards:
            lines += [f"## {b['source']}", "", "| page | " + " | ".join(names) + " |",
                      "|---" * (len(names) + 1) + "|"]
            lines += ["| " + " | ".join([s["stem"]] + [str(_truncate((s["data"] or {}).get(n))).replace("|", "\\|")
                                                       for n in names]) + " |" for s in b["samples"]]
            lines.append("")
        return "\n".join(lines)
    tmpl = (templates_dir() / "artifacts" / "review-board.html").read_text(encoding="utf-8")
    paths = []
    for b in boards:
        out = ws.state_dir / "review" / ds / f"{b['source']}.html"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(tmpl.replace('{"__placeholder__": true}', _script_json(b), 1), encoding="utf-8")
        paths.append(str(out))
    return "\n".join(paths)


def report(ws, ds: str, run_id: str | None = None, fmt: str = "md"):
    """md -> markdown text; json -> JSON text; html -> path of runs/<id>/report.html.
    Without runs (and no run_id) it reports the expected data for review instead."""
    if run_id is None and R.latest_run(ws, ds) is None:
        return samples_review(ws, ds, fmt)
    d = build(ws, ds, run_id)
    if fmt == "md":
        return to_markdown(d)
    if fmt == "json":
        return json.dumps(d, ensure_ascii=False, indent=2, default=str)
    if fmt == "html":
        return str(to_html(d, R.runs_dir(ws) / d["run_id"] / "report.html"))
    raise ValueError("fmt must be md, json or html")
