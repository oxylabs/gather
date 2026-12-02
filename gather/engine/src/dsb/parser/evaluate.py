"""Expected vs actual on every expected fixture (port of validate_parser.run_parser_evaluation),
scored per field with lenient matching. Any implementation conforms via
`cmd --html <file> --url <url>` printing one JSON object on stdout."""
from __future__ import annotations

import json
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from dsb.parser import expected as exp
from dsb.parser import sandbox, schema_prep
from dsb.parser.coverage import coverage
from dsb.parser.validate import preview, values_match


def select_variant(fixtures: Path, stem: str, requires_js: bool | None) -> tuple[str, str] | None:
    """(variant, html): requires_js True -> rendered (fallback raw); False -> raw only;
    unknown -> prefer rendered."""
    rendered = exp.read_html(fixtures, stem, True)
    raw = exp.read_html(fixtures, stem, False)
    if requires_js is False:
        return ("raw", raw) if raw is not None else None
    if rendered is not None:
        return "rendered", rendered
    return ("raw", raw) if raw is not None else None


def _requires_js(source_dir: Path) -> bool | None:
    path = source_dir / "parser" / "parser_config.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("requires_js")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, bool) else None


def run_cmd(cmd: str, html: str, url: str, cwd: Path, timeout: int = 60) -> tuple[Any, str | None]:
    with tempfile.TemporaryDirectory(prefix="dsb-eval-") as tmp:
        html_file = Path(tmp) / "page.html"
        html_file.write_text(html, encoding="utf-8")
        try:
            # The allowlist and a throwaway HOME (PLAN section 9), not os.environ: cloud and git tokens stay out.
            proc = subprocess.run(shlex.split(cmd) + ["--html", str(html_file), "--url", url],
                                  capture_output=True, timeout=timeout, cwd=cwd, env=sandbox.sandbox_env(tmp))
        except subprocess.TimeoutExpired:
            return None, f"command timed out after {timeout}s"
        except OSError as exc:
            return None, f"command failed to start: {exc}"
    if proc.returncode != 0:
        return None, f"exit {proc.returncode}: {proc.stderr.decode('utf-8', 'replace')[-500:]}"
    try:
        return json.loads(proc.stdout.decode("utf-8")), None
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, f"stdout is not JSON: {proc.stdout[:200]!r}"


def _ratio(num: int, den: int) -> float:
    return round(num / den, 4) if den else 1.0


def _f1(p: float, r: float) -> float:
    return round(2 * p * r / (p + r), 4) if p + r else 0.0


def evaluate_at(source_dir: Path, cmd: str | None = None, min_f1: float | None = None,
                cwd: Path | None = None, timeout: int = 30) -> dict:
    source_dir = Path(source_dir)
    fixtures = source_dir / "fixtures"
    schema = schema_prep.load_dataset_schema(source_dir)
    fields = list(schema.get("properties", {}))
    parser_path = source_dir / "parser" / "parser.py"
    if cmd is None and not parser_path.exists():
        raise FileNotFoundError("parser/parser.py not found; run assemble first")
    expected_files = exp.list_at(fixtures)
    if not expected_files:
        raise FileNotFoundError("no expected files in fixtures/; save expected data first")

    requires_js = _requires_js(source_dir)
    urls = exp.stem_urls(fixtures)
    counts = {f: {"tp": 0, "fp": 0, "fn": 0} for f in fields}
    failures, pages, actuals = [], [], []
    for item in expected_files:
        stem = item["stem"]
        want = exp.load_at(fixtures, stem) or {}
        variant, html = select_variant(fixtures, stem, requires_js) or (None, None)
        url = urls.get(stem) or item["source_url"]
        if html is None:  # still scored (as misses): skipping it could leave nothing to score and report F1 1.0
            got, error = {}, "no suitable HTML file"
        elif cmd:
            got, error = run_cmd(cmd, html, url, Path(cwd or source_dir), timeout * 2)
        else:
            got, error = sandbox.run_parser(parser_path, html, url, timeout)
        if error is None and not isinstance(got, dict):
            error = f"output is {type(got).__name__}, expected a JSON object"
        pages.append({"stem": stem, "variant": variant, "error": error})
        got = got if isinstance(got, dict) else {}
        if error is None:
            actuals.append(got)
        for f in fields:
            e, a = want.get(f), got.get(f)
            e_set, a_set = not schema_prep.is_empty(e), not schema_prep.is_empty(a)
            c = counts[f]
            if e_set and a_set and values_match(e, a):
                c["tp"] += 1
                continue
            if a_set:
                c["fp"] += 1
            if e_set:
                c["fn"] += 1
            if e_set or a_set:
                kind = "missing" if not a_set else "unexpected" if not e_set else "mismatch"
                failures.append({"stem": stem, "field": f, "kind": kind,
                                 "expected": preview(e), "actual": preview(a)})

    per_field = {}
    for f, c in counts.items():
        p, r = _ratio(c["tp"], c["tp"] + c["fp"]), _ratio(c["tp"], c["tp"] + c["fn"])
        per_field[f] = {"precision": p, "recall": r, "f1": _f1(p, r), **c}
    tp, fp, fn = (sum(c[k] for c in counts.values()) for k in ("tp", "fp", "fn"))
    p, r = _ratio(tp, tp + fp), _ratio(tp, tp + fn)
    overall = {"precision": p, "recall": r, "f1": _f1(p, r), "pages": len(pages),
               "page_errors": sum(1 for pg in pages if pg["error"])}
    if min_f1 is not None:
        overall["min_f1"] = min_f1
        overall["failing_fields"] = [f for f, m in per_field.items() if m["f1"] < min_f1]
        overall["passed"] = not overall["failing_fields"] and not overall["page_errors"]
    report = {"per_field": per_field, "overall": overall, "failures": failures, "pages": pages,
              "fill_rates": coverage(actuals, schema), "cmd": cmd, "requires_js": requires_js}
    out = source_dir / "parser" / "eval.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def evaluate_map_at(source_dir: Path, map_rel: str = "map.py", timeout: int = 30) -> dict:
    """target/serp sources: run map.py over the parsed Web API samples (fixtures/target/*.json, saved by
    net.fetch_target). There is no expected data, so the report is fill rates, failures and a preview."""
    source_dir = Path(source_dir)
    map_path = source_dir / map_rel
    if not map_path.is_file():
        raise FileNotFoundError(f"{map_rel} not found; write it in the map stage")
    samples = sorted((source_dir / "fixtures" / "target").glob("*.json"))
    if not samples:
        raise FileNotFoundError("no samples in fixtures/target/; fetch some with net.fetch_target first")
    loaded = [(p, json.loads(p.read_text(encoding="utf-8"))) for p in samples]
    schema = schema_prep.load_dataset_schema(source_dir)
    records, failures = [], []
    for path, sample in loaded:
        arg = str(sample.get("query") or sample.get("url") or "")
        data, error = sandbox.run_field(map_path, "map", sample.get("parsed"), arg, timeout)
        rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
        if error or not rows:
            failures.append({"sample": path.name, "error": error or f"map() returned {preview(data)}"})
        records += [r for r in rows if isinstance(r, dict)]
    report = {"kind": "map", "samples": len(loaded), "records": len(records), "failures": failures,
              "fill_rates": coverage(records, schema), "preview": records[:1],
              "overall": {"passed": not failures and bool(records)}}
    (source_dir / "map_eval.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def evaluate(ws, ds, src, cmd=None, min_f1=None) -> dict:
    from dsb import spec as S  # lazy: spec is the engine-core module

    sd = ws.source_dir(ds, src)
    source = S.load_source(ws, ds, src) if (sd / "source.yaml").is_file() else None
    if source is not None and source.kind != "site" and cmd is None:
        return evaluate_map_at(sd, (source.extract or {}).get("map", "map.py"))
    return evaluate_at(sd, cmd=cmd, min_f1=min_f1, cwd=Path(ws.root))
