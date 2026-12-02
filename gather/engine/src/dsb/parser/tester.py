"""Ad-hoc parser test on new URLs (port of server.py:878-929 /api/test-parser and parser-tester.tsx).

Fetches each URL through the Web API with the pinned profile (nothing written to fixtures),
runs parser.py in the sandbox and scores coverage with the app's thresholds."""
from __future__ import annotations

import asyncio

from dsb.parser import sandbox, schema_prep
from dsb.parser.coverage import coverage, score
from dsb.parser.validate import preview

# parser-tester.tsx: per-field summary >=80 % ok / >=50 % warn; per-URL badge >=90 % ok / >=70 % warn.
THRESHOLDS = {"field": {"ok": 0.8, "warn": 0.5}, "url": {"ok": 0.9, "warn": 0.7}}


class TesterError(RuntimeError):
    pass


def _level(rate: float, kind: str) -> str:
    t = THRESHOLDS[kind]
    return "ok" if rate >= t["ok"] else ("warn" if rate >= t["warn"] else "fail")


def _profile(ws, ds: str, src: str, render: bool | None) -> tuple[dict, list[str]]:
    from dsb import spec as S
    from dsb.run import resolve_profile

    sd = ws.source_dir(ds, src)
    s = S.load_source(ws, ds, src)
    if s.kind != "site":
        raise TesterError(f"{src}: test_urls runs parser.py on site sources; use evaluate for {s.kind} sources")
    prof = resolve_profile(s, sd)
    if render is not None:  # the tester's Render-JS toggle overrides the pinned profile
        prof["render"] = "html" if render else None
    return prof, s.domains


async def test_urls(ws, ds: str, src: str, urls: list[str], *, client, render: bool | None = None) -> dict:
    """{per_url:[{url, status, ok, coverage, level, data_preview | error}], per_field:{f: fill_rate}, verdict,
    thresholds}."""
    from dsb.fetch import host_allowed, is_url_valid
    from dsb.run import to_records

    sd = ws.source_dir(ds, src)
    parser = sd / "parser" / "parser.py"
    if not parser.is_file():
        raise TesterError("No parser.py found. Build a parser first.")
    prof, domains = _profile(ws, ds, src, render)
    schema = schema_prep.load_dataset_schema(sd)
    props = schema.get("properties") or {}
    urls = list(dict.fromkeys(u.strip() for u in urls if u and u.strip()))
    if not urls:
        raise TesterError("no URLs to test")

    async def one(url: str) -> tuple[dict, list[dict]]:
        if not is_url_valid(url):
            return {"url": url, "status": "invalid", "ok": False, "coverage": 0.0, "error": "not an absolute http(s) URL"}, []
        if not host_allowed(url, domains):
            return {"url": url, "status": "refused", "ok": False, "coverage": 0.0,
                    "error": f"host not in source domains {domains}"}, []
        res = await client.fetch(url, **prof)
        row = {"url": url, "status": res.status, "status_code": res.status_code, "ok": False, "coverage": 0.0}
        if not res.ok:
            return {**row, "error": f"Failed to fetch URL: {res.error or res.status}"}, []
        if not res.html:
            return {**row, "error": "No HTML content returned"}, []
        data, err = await asyncio.to_thread(sandbox.run_parser, parser, res.html, url)
        records = to_records(data)
        if err or not records:
            return {**row, "error": err or "parser returned nothing"}, []
        # computeDocumentAverageCoverage: mean schema score over top-level fields, per record
        cov = sum(sum(score(n, r.get(f)) for f, n in props.items()) / max(len(props), 1) for r in records) / len(records)
        return {**row, "ok": True, "coverage": round(cov, 3), "level": _level(cov, "url"),
                "data_preview": preview(data, 1000)}, records

    done = await asyncio.gather(*(one(u) for u in urls))
    per_url = [r for r, _ in done]
    records = [rec for _, recs in done for rec in recs]
    per_field = {f: round(v, 3) for f, v in coverage(records, schema).items()}
    overall = sum(per_field.values()) / len(per_field) if per_field else 0.0
    succeeded = sum(r["ok"] for r in per_url)
    # TestOutcomeBanner (all / some / none succeeded) combined with the coverage summary badge (>=80 / >=50)
    if succeeded == 0 or _level(overall, "field") == "fail":
        verdict = "fail"
    elif succeeded == len(per_url) and _level(overall, "field") == "ok":
        verdict = "pass"
    else:
        verdict = "warn"
    return {"per_url": per_url, "per_field": per_field,
            "field_levels": {f: _level(v, "field") for f, v in per_field.items()},
            "overall": round(overall, 3), "succeeded": succeeded, "failed": len(per_url) - succeeded,
            "verdict": verdict, "thresholds": THRESHOLDS, "render": prof["render"]}
