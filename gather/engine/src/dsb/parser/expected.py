"""Expected-data files and fixture access (port of mcp_tools/extract_data.py:29-94).

Only this module writes `fixtures/page_N_expected.txt`; agents return JSON and the tool writes it.
Format: line 1 `source_url: <url>`, line 2 `source_file: page_N_rendered.html`, then pretty JSON.
"""
from __future__ import annotations

import copy
import gzip
import json
import re
import time
from pathlib import Path
from typing import Any

from dsb.parser import schema_prep

_STEM_RE = re.compile(r"^(page_\d+)(_rendered)?\.html(\.gz)?$")


def _num(stem: str) -> int:
    return int(stem.split("_")[1])


# --- fixtures -------------------------------------------------------------

def stem_urls(fixtures: Path) -> dict[str, str]:
    """{page_stem: url} from url_map.json."""
    path = Path(fixtures) / "url_map.json"
    if not path.exists():
        return {}
    url_map = json.loads(path.read_text(encoding="utf-8"))
    return {info["page_stem"]: url for url, info in url_map.items() if isinstance(info, dict) and info.get("page_stem")}


def stems(fixtures: Path) -> list[str]:
    """Page stems that have at least one stored HTML variant, in page order."""
    found = {m.group(1) for p in Path(fixtures).glob("page_*.html*") if (m := _STEM_RE.match(p.name))}
    return sorted(found, key=_num)


def read_html(fixtures: Path, stem: str, rendered: bool) -> str | None:
    base = Path(fixtures) / (f"{stem}_rendered.html" if rendered else f"{stem}.html")
    gz = base.with_name(base.name + ".gz")
    if gz.exists():
        return gzip.decompress(gz.read_bytes()).decode("utf-8", errors="replace")
    if base.exists():
        return base.read_text(encoding="utf-8", errors="replace")
    return None


# --- expected files -------------------------------------------------------

def expected_path(fixtures: Path, stem: str) -> Path:
    return Path(fixtures) / f"{stem}_expected.txt"


def read_expected(path: Path) -> tuple[dict, Any]:
    """(headers, data) of an expected file; data is None when the JSON part is missing or invalid."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    headers = {}
    for line in lines:
        if line.startswith("{"):
            break
        key, _, value = line.partition(":")
        headers[key.strip()] = value.strip()
    start = next((i for i, line in enumerate(lines) if line.startswith("{")), None)
    try:
        data = json.loads("\n".join(lines[start:])) if start is not None else None
    except json.JSONDecodeError:
        data = None
    return headers, data


def load_at(fixtures: Path, stem: str) -> dict | None:
    path = expected_path(fixtures, stem)
    return read_expected(path)[1] if path.exists() else None


def list_at(fixtures: Path) -> list[dict]:
    out = []
    for path in sorted(Path(fixtures).glob("page_*_expected.txt"), key=lambda p: _num(p.name)):
        headers, data = read_expected(path)
        data = data if isinstance(data, dict) else {}
        out.append({"stem": path.name[: -len("_expected.txt")], "path": str(path),
                    "source_url": headers.get("source_url", ""),
                    "fields": sorted(k for k, v in data.items() if not schema_prep.is_empty(v)),
                    "null_fields": sorted(k for k, v in data.items() if schema_prep.is_empty(v))})
    return out


def _write(fixtures: Path, stem: str, data: dict, prepared: dict, reviewer: str | None, action: str) -> dict:
    try:
        schema_prep.fill_missing(prepared, data)
    except TypeError as exc:
        return {"ok": False, "stem": stem, "errors": [{"field": "root", "message": str(exc)}]}
    errors = schema_prep.data_errors(data, prepared)
    if errors:
        return {"ok": False, "stem": stem, "errors": errors}
    url = stem_urls(fixtures).get(stem, "")
    # shortcut: a fixture without a rendered variant points at the raw file instead
    source_file = f"{stem}_rendered.html" if read_html(fixtures, stem, True) is not None or \
        read_html(fixtures, stem, False) is None else f"{stem}.html"
    path = expected_path(fixtures, stem)
    text = "\n".join([f"source_url: {url}", f"source_file: {source_file}",
                      json.dumps(data, indent=2, ensure_ascii=False)])
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    if reviewer:
        with (Path(fixtures) / "expected_log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"stem": stem, "action": action, "by": reviewer, "at": time.time()}) + "\n")
    return {"ok": True, "stem": stem, "saved_to": str(path), "source_url": url,
            "extracted_fields": sorted(k for k, v in data.items() if not schema_prep.is_empty(v)),
            "null_fields": sorted(k for k, v in data.items() if schema_prep.is_empty(v))}


def save_at(fixtures: Path, schema: dict, stem: str, data: Any, reviewer: str | None = None) -> dict:
    """Validate against the prepared schema, fill missing keys, write the expected file.
    Returns {ok, ...metadata} or {ok: False, errors: [{field, message}]} without writing."""
    if not re.fullmatch(r"page_\d+", stem):
        raise ValueError(f"invalid page stem: {stem!r}")
    return _write(Path(fixtures), stem, copy.deepcopy(data), schema_prep.prepare(schema), reviewer, "save")


def _set_path(data: dict, dotted: str, value: Any) -> None:
    keys = [int(k) if k.isdigit() else k for k in dotted.split(".")]
    node = data
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value


def patch_at(fixtures: Path, schema: dict, stem: str, changes: dict, reviewer: str) -> dict:
    """Change only the named fields (top-level names or dotted paths like `offers.0.price`)."""
    data = load_at(fixtures, stem)
    if not isinstance(data, dict):
        raise FileNotFoundError(f"no expected data for {stem}")
    prepared = schema_prep.prepare(schema)
    unknown = [k for k in changes if k.split(".")[0] not in prepared.get("properties", {})]
    if unknown:
        return {"ok": False, "stem": stem, "errors": [{"field": k, "message": "not in schema"} for k in unknown]}
    try:
        for key, value in changes.items():
            _set_path(data, key, value)
    except (KeyError, IndexError, TypeError) as exc:
        return {"ok": False, "stem": stem, "errors": [{"field": str(exc), "message": "path not found"}]}
    return _write(Path(fixtures), stem, data, prepared, reviewer, "patch")


# --- (ws, ds, src) wrappers ----------------------------------------------

def _ctx(ws, ds, src) -> tuple[Path, dict]:
    source_dir = Path(ws.source_dir(ds, src))
    return source_dir / "fixtures", schema_prep.load_dataset_schema(source_dir)


def save(ws, ds, src, stem, data, reviewer=None) -> dict:
    fixtures, schema = _ctx(ws, ds, src)
    return save_at(fixtures, schema, stem, data, reviewer)


def patch(ws, ds, src, stem, changes, reviewer) -> dict:
    fixtures, schema = _ctx(ws, ds, src)
    return patch_at(fixtures, schema, stem, changes, reviewer)


def load(ws, ds, src, stem) -> dict | None:
    return load_at(Path(ws.source_dir(ds, src)) / "fixtures", stem)


def list_expected(ws, ds, src) -> list[dict]:
    return list_at(Path(ws.source_dir(ds, src)) / "fixtures")
