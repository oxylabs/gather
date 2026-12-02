"""Standalone project export (port of export/packager.py with the PLAN §1.5 fixes): the runtime run.py,
each source's crawler and self-contained parser.py with parse(html, url), the pinned fetch profile
(requires_js honoured), Dockerfile with .dockerignore, .gitignore, README. `.env*` files are never copied
and the output is secret-scanned before it is moved into place, always into a new or empty folder."""
from __future__ import annotations

import os
import re
import secrets
import shutil
from pathlib import Path

from dsb import crawl
from dsb import spec as S
from dsb.creds import _SECRET_VARS
from dsb.run import resolve_profile
from dsb.workspace import atomic_write_json, now_iso

MARKER = ".dsb-export"
RUNTIME_FILES = ("run.py", "Dockerfile", ".dockerignore", ".gitignore", "requirements.txt", ".env.example")
SINK_PACKAGES = {"s3": "boto3>=1.28.0", "kafka": "confluent-kafka>=2.3.0"}  # commented out in requirements.txt
SECRET_ENV = (*_SECRET_VARS, "AWS_SECRET_ACCESS_KEY", "KAFKA_SASL_PASSWORD")
_CRED = r"\b(?:WSA|RTC|DSB|OXY[A-Z]*)_[A-Z_]*(?:KEY|PASSWORD|USERNAME|TOKEN)\b"
SECRET_PATTERNS = [
    # NAME = value, NAME: value, os.environ["NAME"] = "value" (a quoted value may hold any symbol)
    ("credential assignment", re.compile(
        rf"(?i){_CRED}['\"\]]*\s*[:=]\s*(?:['\"][^'\"]{{6,}}['\"]|[A-Za-z0-9_\-+/=.@]{{6,}})")),
    # os.environ.setdefault("NAME", "value"), os.getenv("NAME", "default"), {"NAME", "value"}
    ("credential default", re.compile(rf"(?i){_CRED}['\"]\s*,\s*['\"][^'\"]{{6,}}['\"]")),
    # Basic auth written inline: auth=("user", "password"), httpx.BasicAuth("user", "password")
    ("basic-auth tuple", re.compile(
        r"(?i)(?:\bauth\s*=\s*|BasicAuth\s*)\(\s*['\"][^'\"]+['\"]\s*,\s*['\"][^'\"]{4,}['\"]\s*\)")),
    ("authorization header", re.compile(r"(?i)authorization['\"]?\s*[:=]\s*['\"]?(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")),
    ("credentials in URL", re.compile(r"https?://[^/\s:@'\"]+:[^/\s@'\"]+@")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]


STORAGE_TYPES = ("local", "s3", "kafka")


class ExportError(RuntimeError):
    def __init__(self, message: str, findings: list[dict] | None = None):
        super().__init__(message)
        self.findings = findings or []


def _ignore(directory, names):
    return [n for n in names if n in crawl.SKIP_PARTS or n == ".env" or n.startswith(".env")
            or n.endswith((".pyc", ".log"))]


def secret_scan(root: Path, env=None) -> list[dict]:
    """[{file, line, kind}] for .env files, known credential values from the environment, and secret patterns."""
    from dsb.creds import _val

    from dsb.creds import fingerprint_matcher

    env = os.environ if env is None else env
    values = {v for n in SECRET_ENV if (v := _val(env, n)) and len(v) >= 6}
    contains = fingerprint_matcher(d) if (d := _val(env, "DSB_PLUGIN_DATA")) else None
    findings = []
    for p in sorted(Path(root).rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(root))
        if p.name.startswith(".env") and p.name != ".env.example":
            findings.append({"file": rel, "line": 0, "kind": ".env file"})
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            kinds = [k for k, rx in SECRET_PATTERNS if rx.search(line)]
            if any(v in line for v in values) or (contains and contains(line)):
                kinds.append("credential value from the environment")
            findings += [{"file": rel, "line": i, "kind": k} for k in kinds]
    return findings


def _sources_table(rows: list[dict]) -> str:
    lines = ["| Source | Kind | Discovery | Render | Geo | Run by run.py |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['source']} | {r['kind']} | {r['strategy']} | {r['render'] or 'no'} | "
                     f"{r['geo'] or 'from the URL'} | {'yes' if r['runnable'] else 'no: ' + r['note']} |")
    return "\n".join(lines)


def export_project(ws, ds: str, out_dir: Path | str | None = None, storage_type: str = "local") -> Path:
    """Write the standalone project to out_dir (default <workspace>/exports/<ds>/project) and return its absolute
    path. Nothing is replaced: when out_dir holds anything, the project goes to <out_dir>-2, -3 ... instead.
    storage_type is the exported run.py's default output sink (local, s3 or kafka)."""
    if storage_type not in STORAGE_TYPES:
        raise ExportError(f"storage_type must be one of {', '.join(STORAGE_TYPES)}")
    tdir = crawl.templates_dir()
    base = Path(out_dir) if out_dir else ws.export_dir(ds, "project")
    base = base if base.is_absolute() else ws.root / base
    out, n = base, 1
    while out.exists() and (not out.is_dir() or any(out.iterdir())):
        n += 1
        out = base.with_name(f"{base.name}-{n}")
    dspec = S.load_dataset(ws, ds)
    ws.make_export_dir(out.parent)  # under exports/ this also puts exports/ in the workspace .gitignore
    while True:  # mkdir fails on an existing path: the scratch folder is always one this call made
        tmp = out.with_name(f"{out.name}.{secrets.token_hex(4)}.dsb-tmp")
        try:
            tmp.mkdir()
            break
        except FileExistsError:
            continue
    try:
        for name in RUNTIME_FILES:
            shutil.copy2(tdir / "export" / name, tmp / name)
        if pkg := SINK_PACKAGES.get(storage_type):  # the Docker image installs requirements.txt and nothing else
            req = tmp / "requirements.txt"
            req.write_text(req.read_text(encoding="utf-8").replace(f"# {pkg}", pkg), encoding="utf-8")
        run_py = (tmp / "run.py").read_text(encoding="utf-8")
        (tmp / "run.py").write_text(run_py.replace('DEFAULT_STORAGE = "local"', f'DEFAULT_STORAGE = "{storage_type}"'),
                                    encoding="utf-8")
        rows = []
        for src in dspec.sources:
            sd = ws.source_dir(ds, src)
            spec = S.load_source(ws, ds, src)
            strategy = (spec.discovery or {}).get("strategy", "code")
            profile = resolve_profile(spec, sd)
            dest = tmp / "sources" / src
            dest.mkdir(parents=True)
            fetch = dict(profile)
            atomic_write_json(dest / "source.json", {"kind": spec.kind, "fetch": fetch,
                                                     "discovery": spec.discovery, "extract": spec.extract})
            note = ""
            if spec.kind == "site":
                if strategy == "code" and (sd / "crawler" / "main.py").is_file():
                    shutil.copytree(sd / "crawler", dest / "crawler", ignore=_ignore)
                    crawl.sync_canonical(dest / "crawler")
                elif strategy != "code":  # run.py discovers (sitemap, listing, url_list) and fetches with scraper.py
                    (dest / "crawler").mkdir()
                    shutil.copy2(tdir / "crawler" / "scraper.py", dest / "crawler" / "scraper.py")
                else:
                    note = "no crawler"
                if (sd / "parser" / "parser.py").is_file():
                    (dest / "parser").mkdir()
                    shutil.copy2(sd / "parser" / "parser.py", dest / "parser" / "parser.py")
                else:
                    note = note or "no parser"
            else:
                map_file = (spec.extract or {}).get("map", "map.py")
                if (sd / map_file).is_file():
                    shutil.copy2(sd / map_file, dest / "map.py")
                else:
                    note = "no map.py"
                if strategy not in ("url_list", "target_search"):
                    note = note or f"{strategy} discovery"
            disc_file = (spec.discovery or {}).get("file")
            if disc_file and (sd / disc_file).is_file():
                (dest / disc_file).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sd / disc_file, dest / disc_file)
            if spec.kind == "site":
                runnable = (dest / "parser" / "parser.py").is_file() and (
                    (dest / "crawler" / "main.py").is_file() or strategy in crawl.DECLARATIVE)
            else:
                runnable = (dest / "map.py").is_file() and strategy in ("url_list", "target_search")
            rows.append({"source": src, "kind": spec.kind, "strategy": strategy, "render": profile["render"],
                         "geo": profile["geo_location"], "runnable": runnable, "note": note})
        readme = (tdir / "export" / "README.md.tmpl").read_text(encoding="utf-8")
        readme = readme.replace("{{dataset}}", ds).replace("{{sources_table}}", _sources_table(rows))
        (tmp / "README.md").write_text(readme.replace("{{storage_type}}", storage_type), encoding="utf-8")
        atomic_write_json(tmp / MARKER, {"dataset": ds, "exported_at": now_iso(), "sources": rows,
                                         "storage_type": storage_type})
        findings = secret_scan(tmp)
        if findings:
            raise ExportError("secret scan found possible credentials; nothing was exported", findings)
        os.replace(tmp, out)  # out is missing or an empty folder: a rename never lands on anything of the user's
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out
