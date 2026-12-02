"""Read-only local browser view of a dataset's run progress and a bounded preview of its output."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from yaml import YAMLError

from dsb import picker, run, spec
from dsb.crawl import templates_dir
from dsb.web_assets import brand_assets
from dsb.workspace import Workspace, check_slug, inside, is_slug

RECENT = 10
COUNTERS = ("done", "total", "ok", "failed", "blocked", "thin", "records", "discovered")
_servers: dict[tuple[Path, str], ThreadingHTTPServer] = {}
_lock = threading.Lock()


def _local_file(ws: Workspace, path: Path) -> Path:
    # Recheck on each poll: the workspace can change while the page stays open.
    if inside(ws.root, path) != path or path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    return path


def _json(ws, path):
    try:
        data = json.loads(_local_file(ws, path).read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _listing_field(row, page_type):
    listing = page_type == "Product Listing Page"
    fields = [k for k, v in row.items() if isinstance(v, list) and not k.startswith("_")]
    # Older API-page datasets did not always declare a listing page type.
    public = {k for k in row if not k.startswith("_")}
    for name in ("items", "products"):
        if name not in fields:
            continue
        wrapper = public <= {name, "url"} and any(isinstance(item, dict) for item in row[name][:3])
        if listing or wrapper:
            return name
    return fields[0] if listing and len(fields) == 1 else None


def _samples(ws, path, manifest, page_type):
    """Project a bounded sample into the tabular export shape, keeping the source JSONL intact."""
    rows = []
    field = manifest.get("explode") if isinstance(manifest.get("explode"), str) else None
    try:
        with _local_file(ws, path).open("rb") as stream:
            for _ in range(3):
                line = stream.readline(2 * 1024 * 1024)
                if not line.endswith(b"\n"):
                    break
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                if "explode" not in manifest and not field:
                    field = _listing_field(row, page_type)
                if field and isinstance(row.get(field), list):
                    row[field] = row[field][:3]
                records = run.explode_record(row, field) if field else [row]
                for record in records:
                    cells = {}
                    for key, value in run.flatten(record).items():
                        if key.startswith("_"):
                            continue
                        text = run._as_str(value) or ""
                        cells[key[:100]] = text[:180] + ("…" if len(text) > 180 else "")
                        if len(cells) == 10:
                            break
                    if cells:
                        rows.append(cells)
                    if len(rows) == 3:
                        return rows, field
    except (OSError, ValueError, RecursionError):
        pass
    return rows, field


def snapshot(ws: Workspace, dataset: str, selected: str | None) -> dict:
    root = run.runs_dir(ws)
    if inside(ws.root, root) != root or root.is_symlink():
        raise ValueError("Invalid run folder")
    if selected and not run._plain_run_id(selected):
        raise ValueError("Invalid run ID")
    runs = []
    meta = {}
    # Run IDs sort by start time. Only the selected run's progress and preview are read.
    for folder in sorted(root.iterdir(), reverse=True) if root.is_dir() else ():
        candidate = _json(ws, folder / "run.json")
        if candidate.get("dataset") != dataset or run._meta_problem(candidate, folder.name):
            continue
        if len(runs) < RECENT or folder.name == selected:
            runs.append(folder.name)
        if folder.name == selected or (not selected and not meta):
            meta = candidate
        if len(runs) >= RECENT and meta:
            break
    if selected and not meta:
        raise LookupError("This run is no longer available for this dataset.")
    result = {"dataset": dataset, "runs": runs, "run": None}
    if not meta:
        return result

    folder = root / meta["run_id"]
    prog = _json(ws, folder / "progress.json")
    stats = prog or meta.get("stats") or {}
    state = meta.get("status") or prog.get("status")
    reason = meta.get("reason") or prog.get("reason")
    if state == "running":
        if run.is_active(meta):
            state = prog.get("status") or state
        else:
            state, reason = "stopped", "The run process exited."
    source_stats = prog.get("sources") or {}
    manifest = _json(ws, folder / run.EXPORT_RECORD)
    sources = []
    for name in meta.get("sources") or source_stats:
        if not is_slug(name):
            continue
        counters = source_stats.get(name) or {}
        page_type = None
        if "explode" not in manifest:
            try:
                cfg = spec.read_source(_local_file(ws, folder / "snapshot" / name / "source.yaml"))
                page_type = (cfg.preferences or {}).get("page_type")
            except (OSError, ValueError, YAMLError):
                pass
        samples, field = _samples(ws, folder / "out" / f"{name}.jsonl", manifest, page_type)
        sources.append({"name": name, **{k: counters.get(k) for k in (*COUNTERS, "phase", "discovery_pages")},
                        "samples": samples, "sample_field": field})
    qa = prog.get("qa") or {}
    result["run"] = {"id": meta["run_id"], "status": state, "reason": reason, "sources": sources,
                     "exported_rows": manifest.get("record_count"),
                     "started_at": meta.get("started_at"), "updated_at": prog.get("updated_at") or meta.get("finished_at"),
                     **{k: stats.get(k) for k in (*COUNTERS, "phase", "urls_per_second", "eta_seconds")},
                     "qa": {k: qa.get(k) for k in ("state", "checkpoints", "quarantined")}}
    return result


def make_server(ws: Workspace, dataset: str) -> ThreadingHTTPServer:
    check_slug(dataset, "dataset")
    if not inside(ws.root, ws.dataset_dir(dataset) / "dataset.yaml").is_file():
        raise ValueError(f"Unknown dataset {dataset!r}")
    assets = templates_dir() / "progress"
    files = {"/": ("text/html; charset=utf-8", (assets / "index.html").read_bytes()),
             "/ui.js": ("text/javascript; charset=utf-8", (assets / "ui.js").read_bytes()), **brand_assets()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_body(self, status, kind, body):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "font-src 'self'; img-src 'self'; "
                             "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            port = self.server.server_port
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self.send_error(403)
                return
            url = urlsplit(self.path)
            if url.path in files:
                self.send_body(200, *files[url.path])
            elif url.path == "/progress":
                try:
                    data = snapshot(ws, dataset, parse_qs(url.query).get("run", [None])[0])
                except (ValueError, OSError, LookupError):
                    self.send_body(404, "application/json", b'{"error":"Run unavailable"}')
                    return
                self.send_body(200, "application/json", json.dumps(data).encode())
            else:
                self.send_error(404)

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def link(ws: Workspace, dataset: str, *, open_browser: bool = True) -> dict:
    """Used by the lab server. One listener per project and dataset for the lifetime of the process."""
    with _lock:
        key = (ws.root, dataset)
        if key not in _servers:
            server = make_server(ws, dataset)
            _servers[key] = server
            threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{_servers[key].server_port}/"
    opened = open_browser and picker.open_in_browser(url)
    result = {"url": url, "opened": opened}
    if not opened and picker.no_local_browser() == "ssh":
        result["ssh_command"] = picker.ssh_tunnel(url)
    return result
