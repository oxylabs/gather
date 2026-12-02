"""Drift check (P3): re-run the parser on the saved fixtures and, optionally, on fresh live samples, and
compare field fill rates with the baseline in parser/eval.json. Never rewrites eval.json."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from dsb.parser import expected as exp
from dsb.parser import sandbox, schema_prep
from dsb.parser.coverage import coverage
from dsb.parser.evaluate import _requires_js, select_variant
from dsb.run import resolve_profile, to_records

DROP = 0.10  # a fall of more than 10 points is drift


def _rates(records: list[dict], schema: dict) -> dict:
    return {f: round(v, 3) for f, v in coverage(records, schema).items()}


def fixture_rates(source_dir: Path, schema: dict) -> dict:
    """{fill_rates, pages, errors} of parser/parser.py over every fixture (the variant evaluate would pick)."""
    sd = Path(source_dir)
    fixtures, parser = sd / "fixtures", sd / "parser" / "parser.py"
    requires_js = _requires_js(sd)
    urls = exp.stem_urls(fixtures)
    records, errors, pages = [], [], 0
    for stem in exp.stems(fixtures):
        picked = select_variant(fixtures, stem, requires_js)
        if picked is None:
            continue
        pages += 1
        data, err = sandbox.run_parser(parser, picked[1], urls.get(stem, ""))
        if err:
            errors.append({"stem": stem, "error": err})
        records += to_records(data)
    return {"fill_rates": _rates(records, schema), "pages": pages, "errors": errors}


async def live_rates(source_dir: Path, schema: dict, urls: list[str], client) -> dict:
    """Fetch fresh samples with the pinned profile (never escalated) and parse them."""
    from dsb import spec as S

    sd = Path(source_dir)
    prof = resolve_profile(S.read_source(sd / "source.yaml"), sd)

    async def one(url):
        res = await client.fetch(url, render=prof["render"], geo_location=prof["geo_location"],
                                 user_agent_type=prof["user_agent_type"])
        if not res.ok:
            return url, None, f"fetch {res.status}: {res.error}"
        data, err = await asyncio.to_thread(sandbox.run_parser, sd / "parser" / "parser.py", res.html, url)
        return url, data, err

    results = await asyncio.gather(*(one(u) for u in urls))
    records = [r for _, data, err in results if not err for r in to_records(data)]
    return {"fill_rates": _rates(records, schema), "pages": len(urls),
            "errors": [{"url": u, "error": e} for u, _, e in results if e]}


def compare(baseline: dict, current: dict, drop: float = DROP) -> list[dict]:
    rows = []
    for f, base in baseline.items():
        now = current.get(f)
        if now is not None and base - now > drop:
            rows.append({"field": f, "baseline": base, "now": now, "drop": round(base - now, 3)})
    return rows


def check_drift_at(source_dir: Path, sample_urls=None, *, client=None, drop: float = DROP) -> dict:
    sd = Path(source_dir)
    schema = schema_prep.prepare(schema_prep.load_dataset_schema(sd))
    try:
        baseline_eval = json.loads((sd / "parser" / "eval.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        baseline_eval = None
    baseline = (baseline_eval or {}).get("fill_rates") or {}
    fx = fixture_rates(sd, schema)
    report = {"baseline": baseline, "baseline_f1": ((baseline_eval or {}).get("overall") or {}).get("f1"),
              "fixtures": fx, "fixture_drift": compare(baseline, fx["fill_rates"], drop), "threshold": drop}
    if baseline_eval is None:
        report["warning"] = "no parser/eval.json baseline; run evaluate on an accepted build first"
    if sample_urls:
        if client is None:
            raise ValueError("live samples need a Web API client")
        live = asyncio.run(live_rates(sd, schema, list(sample_urls), client))
        report["live"] = live
        report["live_drift"] = compare(baseline, live["fill_rates"], drop)
    report["drifted"] = bool(report["fixture_drift"] or report.get("live_drift") or fx["errors"])
    return report


def check_drift(ws, ds: str, src: str, sample_urls=None, *, client=None, drop: float = DROP) -> dict:
    """Synchronous (the CLI calls it). Live samples cost requests."""
    return check_drift_at(ws.source_dir(ds, src), sample_urls, client=client, drop=drop)
