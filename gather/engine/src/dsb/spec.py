"""dataset.yaml / source.yaml (spec_version 1, Gather 2.0): dataclasses, validation, load/save."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import yaml

from dsb.geo import _ISO_CODES, normalize_geo
from dsb.workspace import atomic_write

SPEC_VERSION = 1
SOURCE_KINDS = ("site", "target", "serp")
RENDER_MODES = ("auto", "html", None)
USER_AGENT_TYPES = ("desktop", "mobile")  # the Web API's `device`
OUTPUT_FORMATS = ("jsonl", "csv", "parquet")
PAGE_TYPES = ("Product Pages", "Product Listing Page", "Other")  # the app's setup-wizard CrawlPageType
PREFERENCE_KEYS = ("page_type", "page_type_other", "category", "navigation_hints")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ENDPOINT = re.compile(r"^[a-z0-9_-]+(/[a-z0-9_-]+){0,3}$")  # a Web API dedicated scraper, e.g. amazon/product
_ENDPOINT_HINT = ("a Web API path (e.g. amazon/product, amazon/search, walmart/product, google/search, "
                  "google/shopping/search, bing/search; list: GET /v1/scrapers)")
AGENT_BROWSER_REMOVED = ("discovery.agent_browser: Agent Browser was removed from Gather; delete this key and "
                         "discover the URLs through the Web API (/gather:crawler rewrites a crawler that "
                         "used it)")


class SpecError(ValueError):
    def __init__(self, path, errors: list[str]):
        self.errors = errors
        super().__init__(f"{path}: " + "; ".join(errors))


@dataclass
class FetchProfile:
    provider: str = "webapi"
    geo_location: str | None = None  # ISO-2; a postal code only on amazon* target/serp endpoints
    user_agent_type: str | None = None  # sent as the Web API `device`
    render: str | None = "auto"  # 'auto' only until the parser is approved; then 'html' or None (plain)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DatasetSpec:
    name: str
    schema: str = "schema.json"
    entity: dict | None = None
    outputs: list = field(default_factory=lambda: ["csv"])
    sources: list = field(default_factory=list)
    spec_version: int = SPEC_VERSION
    extra: dict = field(default_factory=dict)  # unknown keys, round-tripped untouched


@dataclass
class SourceSpec:
    id: str
    kind: str = "site"
    fetch: FetchProfile = field(default_factory=FetchProfile)
    domains: list = field(default_factory=list)
    discovery: dict = field(default_factory=dict)
    extract: dict = field(default_factory=dict)
    compliance: dict = field(default_factory=dict)
    preferences: dict = field(default_factory=dict)  # crawl preferences from the setup questions
    spec_version: int = SPEC_VERSION
    extra: dict = field(default_factory=dict)


def _check_version(d: dict, errors: list[str]) -> None:
    if d.get("spec_version") != SPEC_VERSION:
        errors.append(f"spec_version must be {SPEC_VERSION} (got {d.get('spec_version')!r}); run `dsb migrate`")


def validate_fetch(f, postal_ok: bool = False) -> list[str]:
    """postal_ok: geo_location may be a postal code (amazon* endpoints); otherwise it must be a country."""
    if f is None:
        return []
    if not isinstance(f, dict):
        return ["fetch must be a mapping"]
    errors = []
    if f.get("provider", "webapi") != "webapi":
        errors.append("fetch.provider must be 'webapi'")
    if f.get("render", "auto") not in RENDER_MODES:
        errors.append("fetch.render must be 'auto', 'html' or null")
    if f.get("user_agent_type") is not None and f["user_agent_type"] not in USER_AGENT_TYPES:
        errors.append(f"fetch.user_agent_type {f['user_agent_type']!r}: the Web API device is desktop or mobile; "
                      "use desktop or mobile")
    geo = f.get("geo_location")
    if geo is not None and not isinstance(geo, str):
        errors.append("fetch.geo_location must be a string")
    elif geo and not postal_ok and normalize_geo(geo) not in _ISO_CODES:
        errors.append(f"fetch.geo_location {geo!r}: the Web API takes a country code only (e.g. DE)")
    unknown = set(f) - {x.name for x in fields(FetchProfile)}
    if unknown:
        errors.append(f"fetch has unknown keys: {', '.join(sorted(unknown))}")
    return errors


def _validate_endpoints(d: dict) -> list[str]:
    errors = []
    for key in ("discovery", "extract"):
        sec = d.get(key)
        if not isinstance(sec, dict):
            continue
        if "endpoint" in sec and not (isinstance(sec["endpoint"], str) and _ENDPOINT.match(sec["endpoint"])):
            errors.append(f"{key}.endpoint must be {_ENDPOINT_HINT}")
        if isinstance(sec.get("params"), dict) and sec["params"].get("pages") not in (None, 1):
            # N pages are billed for one request and only the first is kept
            errors.append(f"{key}.params.pages: one result page per request; use discovery.pages (each page is "
                          "fetched with start_page)")
        if key == "discovery" and "agent_browser" in sec:
            errors.append(AGENT_BROWSER_REMOVED)
    return errors


def _postal_ok(d: dict) -> bool:
    """Only the amazon* endpoints take a postal code as location; every other one (and /v1/scrape) a country."""
    eps = [sec.get("endpoint") for sec in (d.get("discovery"), d.get("extract"))
           if isinstance(sec, dict) and sec.get("endpoint")]
    return d.get("kind", "site") != "site" and bool(eps) and all(str(e).startswith("amazon") for e in eps)


def validate_dataset(d) -> list[str]:
    if not isinstance(d, dict):
        return ["dataset.yaml must be a mapping"]
    errors: list[str] = []
    _check_version(d, errors)
    if not isinstance(d.get("name"), str) or not _SLUG.match(d["name"]):
        errors.append("name must be a lowercase slug (a-z, 0-9, . _ -)")
    if not isinstance(d.get("schema", "schema.json"), str):
        errors.append("schema must be a file name")
    outputs = d.get("outputs", [])
    if not isinstance(outputs, list) or any(o not in OUTPUT_FORMATS for o in outputs):
        errors.append(f"outputs must be a list of {', '.join(OUTPUT_FORMATS)}")
    srcs = d.get("sources", [])
    if not isinstance(srcs, list) or any(not isinstance(s, str) or not _SLUG.match(s) for s in srcs):
        errors.append("sources must be a list of source ids (slugs)")
    ent = d.get("entity")
    if ent is not None and not (isinstance(ent, dict) and isinstance(ent.get("keys"), list)):
        errors.append("entity must be {keys: [...]}")
    return errors


def validate_source(d) -> list[str]:
    if not isinstance(d, dict):
        return ["source.yaml must be a mapping"]
    errors: list[str] = []
    _check_version(d, errors)
    if not isinstance(d.get("id"), str) or not _SLUG.match(d["id"]):
        errors.append("id must be a lowercase slug (a-z, 0-9, . _ -)")
    if d.get("kind", "site") not in SOURCE_KINDS:
        errors.append(f"kind must be one of {', '.join(SOURCE_KINDS)}")
    errors += validate_fetch(d.get("fetch"), _postal_ok(d))
    doms = d.get("domains", [])
    if not isinstance(doms, list) or any(not isinstance(x, str) or "/" in x for x in doms):
        errors.append("domains must be a list of host names")
    for key in ("discovery", "extract", "compliance"):
        if d.get(key) is not None and not isinstance(d[key], dict):
            errors.append(f"{key} must be a mapping")
    discovery = d.get("discovery")
    if isinstance(discovery, dict) and "sitemap_pattern" in discovery:
        pattern = discovery["sitemap_pattern"]
        if discovery.get("strategy") != "sitemap" or not isinstance(pattern, str) or not pattern.strip():
            errors.append("discovery.sitemap_pattern needs a sitemap strategy and a nonempty URL pattern")
        elif pattern.count("{n}") > 1:
            errors.append("discovery.sitemap_pattern accepts one numbered shard placeholder")
    errors += _validate_endpoints(d)
    errors += validate_preferences(d.get("preferences"))
    return errors


def validate_preferences(p) -> list[str]:
    if p is None:
        return []
    if not isinstance(p, dict):
        return ["preferences must be a mapping"]
    errors = [f"preferences.{k} must be a string" for k in PREFERENCE_KEYS
              if p.get(k) is not None and not isinstance(p[k], str)]
    if isinstance(p.get("page_type"), str) and p["page_type"] not in PAGE_TYPES:
        errors.append(f"preferences.page_type must be one of {', '.join(PAGE_TYPES)}")
    if unknown := set(p) - set(PREFERENCE_KEYS):
        errors.append(f"preferences has unknown keys: {', '.join(sorted(map(str, unknown)))}")
    return errors


def dataset_from_dict(d: dict, path="dataset.yaml") -> DatasetSpec:
    if errors := validate_dataset(d):
        raise SpecError(path, errors)
    known = {f.name for f in fields(DatasetSpec)} - {"extra"}
    return DatasetSpec(**{k: v for k, v in d.items() if k in known},
                       extra={k: v for k, v in d.items() if k not in known})


def source_from_dict(d: dict, path="source.yaml") -> SourceSpec:
    if errors := validate_source(d):
        raise SpecError(path, errors)
    known = {f.name for f in fields(SourceSpec)} - {"extra"}
    kw = {k: v for k, v in d.items() if k in known and v is not None}
    kw["fetch"] = FetchProfile(**(d.get("fetch") or {}))
    # `budget` (older source.yaml files have `budget: {}`) is no longer a spec key: ignored, never written back.
    return SourceSpec(**kw, extra={k: v for k, v in d.items() if k not in known and k != "budget"})


def _to_dict(spec) -> dict:
    d = asdict(spec)
    extra = d.pop("extra")
    order = ["spec_version"] + [k for k in d if k != "spec_version"]
    return {**{k: d[k] for k in order}, **extra}


def _read_yaml(path: Path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def _write_yaml(path: Path, d: dict) -> None:
    atomic_write(Path(path), yaml.safe_dump(d, sort_keys=False, allow_unicode=True))


def read_dataset(path: Path) -> DatasetSpec:
    return dataset_from_dict(_read_yaml(path), path)


def write_dataset(path: Path, spec: DatasetSpec) -> None:
    d = _to_dict(spec)
    if errors := validate_dataset(d):
        raise SpecError(path, errors)
    _write_yaml(path, d)


def read_source(path: Path) -> SourceSpec:
    return source_from_dict(_read_yaml(path), path)


def write_source(path: Path, spec: SourceSpec) -> None:
    d = _to_dict(spec)
    if errors := validate_source(d):
        raise SpecError(path, errors)
    _write_yaml(path, d)


def load_dataset(ws, ds: str) -> DatasetSpec:
    return read_dataset(ws.dataset_dir(ds) / "dataset.yaml")


def save_dataset(ws, spec: DatasetSpec) -> Path:
    path = ws.dataset_dir(spec.name) / "dataset.yaml"
    write_dataset(path, spec)
    return path


def load_source(ws, ds: str, src: str) -> SourceSpec:
    return read_source(ws.source_dir(ds, src) / "source.yaml")


def save_source(ws, ds: str, spec: SourceSpec) -> Path:
    path = ws.source_dir(ds, spec.id) / "source.yaml"
    write_source(path, spec)
    return path
