"""Parser gates (port of agno_coding_agent._validate_field_parser and mcp_tools/validate_parser.py).

validate_field: import-and-run on every fixture variant; the engine decides requires_rendered.
validate_parser: AST self-containment checks, then a run on all fixtures from a temp copy.
validate_expected: expected files exist, are schema-valid and approved for the current inputs.
"""
from __future__ import annotations

import ast
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from dsb.parser import expected as exp
from dsb.parser import sandbox, schema_prep
from dsb.parser.assemble import pin_render

ALLOWED_THIRD_PARTY = {"lxml"}
NUMERIC_TOLERANCE = 0.005


# --- lenient value matching -----------------------------------------------

def _ws(s: str) -> str:
    return " ".join(s.split())


def _as_number(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


def values_match(expected: Any, actual: Any) -> bool:
    """Lenient: whitespace-normalised strings, 0.5% numeric tolerance, longer arrays and
    extra object keys are fine (expected data is a truncated reference, not the truth).
    An empty expectation (None, [], an all-null object: what fill_missing stores) matches anything."""
    if schema_prep.is_empty(expected):
        return True
    if actual is None:
        return False
    if isinstance(expected, (int, float)) or isinstance(actual, (int, float)):
        if isinstance(expected, bool) or isinstance(actual, bool):
            return isinstance(expected, bool) and isinstance(actual, bool) and expected == actual
        e, a = _as_number(expected), _as_number(actual)
        if e is None or a is None:
            return False
        return a == e if e == 0 else abs(a - e) <= NUMERIC_TOLERANCE * abs(e)
    if isinstance(expected, str):
        return isinstance(actual, str) and _ws(expected) == _ws(actual)
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) < len(expected):
            return False
        # one-to-one assignment by augmenting paths: first-fit makes the result depend on item order
        # shortcut: recursion depth is up to len(expected), fine for the truncated expected lists
        fits = [[j for j, a in enumerate(actual) if values_match(e, a)] for e in expected]
        owner: dict[int, int] = {}

        def assign(i: int, seen: set[int]) -> bool:
            for j in fits[i]:
                if j not in seen:
                    seen.add(j)
                    if j not in owner or assign(owner[j], seen):
                        owner[j] = i
                        return True
            return False

        return all(assign(i, set()) for i in range(len(expected)))
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(values_match(v, actual.get(k)) for k, v in expected.items())
    return expected == actual


def preview(value: Any, limit: int = 120) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


# --- static checks --------------------------------------------------------

def _accepts_url(fn: ast.FunctionDef) -> bool:
    a = fn.args
    return bool(a.vararg) or len(a.posonlyargs) + len(a.args) >= 2


def check_imports(tree: ast.AST) -> list[str]:
    errors = []
    allowed = set(sys.stdlib_module_names) | ALLOWED_THIRD_PARTY
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            errors.append(f"line {node.lineno}: relative import is not allowed")
            continue
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
            [node.module] if isinstance(node, ast.ImportFrom) else []
        for name in names:
            if name.split(".")[0] not in allowed:
                errors.append(f"line {node.lineno}: import of '{name}' is not allowed (stdlib and lxml only)")
    return errors


def check_function(tree: ast.Module, name: str) -> list[str]:
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name), None)
    if fn is None:
        return [f"top-level function {name}() not found"]
    if not _accepts_url(fn):
        return [f"{name}() must take two arguments: (html_text, url=\"\")"]
    return []


# --- field gate -----------------------------------------------------------

def field_file(source_dir: Path, field: str) -> Path:
    return Path(source_dir) / "parser" / "fields" / field / f"parse_{field}.py"


def _write_config(source_dir: Path, field: str, requires_rendered: bool) -> None:
    path = Path(source_dir) / "parser" / "parser_config.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    fields = config.setdefault("fields", {})
    fields[field] = {"requires_rendered": requires_rendered}
    config["requires_js"] = any(f.get("requires_rendered") for f in fields.values())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")


def validate_field_at(source_dir: Path, field: str, timeout: int = 30) -> dict:
    """Hard failures only: an exception (when no variant of that page works), or None on every
    variant of a page whose expected value is non-empty. Value mismatches are warnings."""
    source_dir = Path(source_dir)
    fixtures = source_dir / "fixtures"
    path = field_file(source_dir, field)
    result = {"field": field, "passed": False, "per_fixture": [], "requires_rendered": False,
              "failures": [], "warnings": []}
    if not path.exists():
        result["failures"].append(f"parse_{field}.py was not created")
        return result
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as exc:
        result["failures"].append(f"syntax error: {exc}")
        return result
    static = check_imports(tree) + check_function(tree, f"parse_{field}")
    if static:
        result["failures"].extend(static)
        return result

    urls = exp.stem_urls(fixtures)
    expected_vals: dict[str, Any] = {}
    for item in exp.list_at(fixtures):
        data = exp.load_at(fixtures, item["stem"]) or {}
        expected_vals[item["stem"]] = data.get(field)

    for stem in exp.stems(fixtures):
        want = expected_vals.get(stem)
        has_want = not schema_prep.is_empty(want)
        good: dict[str, bool] = {}  # variant -> found what the page needs
        errors = []
        for variant, rendered in (("raw", False), ("rendered", True)):
            html = exp.read_html(fixtures, stem, rendered)
            if html is None:
                continue
            value, error = sandbox.run_field(path, f"parse_{field}", html, urls.get(stem, ""), timeout, bare=True)
            ok = error is None and (not has_want or value is not None)
            match = None if (not has_want or not ok) else values_match(want, value)
            # no expected data for the page: a non-empty value is the only evidence a variant works
            good[variant] = (ok and match is not False) if has_want else (ok and not schema_prep.is_empty(value))
            if error:
                errors.append(f"{stem}{'_rendered' if rendered else ''}.html: raised {error}")
            elif match is False:
                result["warnings"].append(f"{stem} {variant}: expected {preview(want)}, got {preview(value)}")
            result["per_fixture"].append({"stem": stem, "variant": variant, "ok": ok, "match": match,
                                          "value_preview": preview(value), "error": error})
        page_ok = [r["ok"] for r in result["per_fixture"] if r["stem"] == stem]
        if not any(page_ok):
            if errors:
                result["failures"].extend(errors)
            elif page_ok:
                first = "raw" if "raw" in good else "rendered"
                result["failures"].append(f"{stem} ({first}): returned None but expected {preview(want)}")
        # a missing raw variant means its fetch failed or was blocked: plain fetches cannot be trusted either
        if good.get("rendered") and not good.get("raw"):
            result["requires_rendered"] = True

    result["passed"] = not result["failures"]
    if result["passed"]:
        _write_config(source_dir, field, result["requires_rendered"])
    return result


def validate_field(ws, ds, src, field) -> dict:
    return validate_field_at(ws.source_dir(ds, src), field)


# --- assembled parser gate ------------------------------------------------

def _embedded_sources(tree: ast.Module) -> dict[str, str]:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_FIELD_SOURCES" for t in node.targets):
            return ast.literal_eval(node.value)
    return {}


def validate_parser_at(source_dir: Path, timeout: int = 30) -> dict:
    source_dir = Path(source_dir)
    fixtures = source_dir / "fixtures"
    path = source_dir / "parser" / "parser.py"
    result = {"passed": False, "errors": [], "per_fixture": []}
    if not path.exists():
        result["errors"].append("parser/parser.py not found; run assemble first")
        return result
    code = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(code)
        embedded = _embedded_sources(tree)
        result["errors"] += check_imports(tree) + check_function(tree, "parse")
        for name, src in embedded.items():
            result["errors"] += [f"field {name}: {e}" for e in check_imports(ast.parse(src))]
    except (SyntaxError, ValueError) as exc:
        result["errors"].append(f"cannot parse parser.py: {exc}")
    if result["errors"]:
        return result

    urls = exp.stem_urls(fixtures)
    with tempfile.TemporaryDirectory(prefix="dsb-parser-") as tmp:
        copy = Path(tmp) / "parser.py"
        shutil.copyfile(path, copy)
        for stem in exp.stems(fixtures):
            for variant, rendered in (("raw", False), ("rendered", True)):
                html = exp.read_html(fixtures, stem, rendered)
                if html is None:
                    continue
                data, error = sandbox.run_parser(copy, html, urls.get(stem, ""), timeout)
                if error is None and not isinstance(data, dict):
                    error = f"parse() returned {type(data).__name__}, expected a dict"
                filled = sorted(k for k, v in data.items() if not schema_prep.is_empty(v)) if isinstance(data, dict) else []
                result["per_fixture"].append({"stem": stem, "variant": variant, "ok": error is None,
                                              "fields_filled": filled, "error": error})
                if error:
                    result["errors"].append(f"{stem} {variant}: {error}")
    if not result["per_fixture"]:
        result["errors"].append("no fixture HTML found to run the parser on")
    result["passed"] = not result["errors"]
    return result


def validate_parser(ws, ds, src) -> dict:
    res = validate_parser_at(ws.source_dir(ds, src))
    if res["passed"]:
        pin_render(ws, ds, src)
    return res


# --- expected-data gate ---------------------------------------------------

def validate_expected_at(source_dir: Path) -> dict:
    """At least min(2, #fixtures) expected files, each schema-valid against the prepared schema."""
    source_dir = Path(source_dir)
    fixtures = source_dir / "fixtures"
    prepared = schema_prep.prepare(schema_prep.load_dataset_schema(source_dir))
    files = exp.list_at(fixtures)
    errors = []
    need = min(2, len(exp.stems(fixtures))) or 1
    if len(files) < need:
        errors.append(f"{len(files)} expected file(s), need at least {need}")
    for item in files:
        data = exp.load_at(fixtures, item["stem"])
        if not isinstance(data, dict):
            errors.append(f"{item['stem']}: expected file has no JSON object")
            continue
        errors += [f"{item['stem']}: {e['field']}: {e['message']}" for e in schema_prep.data_errors(data, prepared)]
    return {"passed": not errors, "files": [f["stem"] for f in files], "errors": errors}


def validate_expected(ws, ds, src) -> dict:
    result = validate_expected_at(ws.source_dir(ds, src))
    result["approved"] = not ws.is_stale(ds, src, "expected")
    if not result["approved"]:
        result["errors"].append("expected data is not approved for the current schema and fixtures")
        result["passed"] = False
    return result
