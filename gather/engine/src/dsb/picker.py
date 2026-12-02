"""Local click-to-select page (P3): serves a saved fixture with the picker script and records selections.

Port of frontend/src/lib/htmlPreview.ts prepareSelectableHtml (strip scripts and `inert`, inject <base>),
with templates/picker/picker.js as the in-page script. POST /select appends to fixtures/selections.jsonl
and, when a field is named, to fixtures/field_hints.json ({field: [{url, xpath, note}]}, never reset).
GET /selections lists the picks (each with an id); POST /selections/<id> renames one ({field}) and
DELETE /selections/<id> removes one, its picker hint with it. Every saved page is reachable with ?stem=."""
from __future__ import annotations

import getpass
import hashlib
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from lxml import etree

from dsb import html as H
from dsb.fetch import load_url_map, read_fixture
from dsb.report import _script_json  # the one escaper for JSON placed inside a <script>
from dsb.workspace import atomic_write_json, escapes, now_iso

MAX_BODY = 64 * 1024
PICK_FILES = ("selections.jsonl", "field_hints.json")
TYPES = ("string", "number", "integer", "boolean", "array", "object")  # a pick's optional type, as JSON Schema
CONSOLE_BROWSERS = ("www-browser", "links", "links2", "elinks", "lynx", "w3m", "browsh")
MAX_CANDIDATES = 40
_SCRIPT_RE = re.compile(r"<script\b[^<]*(?:(?!</script>)<[^<]*)*</script\s*>", re.I)
_INERT_RE = re.compile(r"""\sinert(?:=(?:"[^"]*"|'[^']*'|[^\s/>]*))?""", re.I)
_lock = threading.Lock()


def strip_scripts(html: str) -> str:
    return _SCRIPT_RE.sub("", html)


def strip_inert(html: str) -> str:
    return _INERT_RE.sub("", html)


def inject_base(html: str, page_url: str) -> str:
    p = urlparse(page_url)
    if not p.scheme or not p.netloc:
        return html
    tag = f'<base href="{p.scheme}://{p.netloc}/">'
    if re.search(r"<head[^>]*>", html, re.I):
        return re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + tag, html, count=1, flags=re.I)
    if re.search(r"<html[^>]*>", html, re.I):
        return re.sub(r"(<html[^>]*>)", lambda m: m.group(1) + f"<head>{tag}</head>", html, count=1, flags=re.I)
    return f"<head>{tag}</head>" + html


def prepare(html: str, page_url: str, config: dict, picker_js: str) -> str:
    """Selectable page: no page scripts, no inert, a <base> for assets, then DSB_PICKER + picker.js."""
    out = inject_base(strip_inert(strip_scripts(html)), page_url)
    # browser translation would rewrite the text a pick records (Chrome offered English for a German shop)
    out = re.sub(r"<html\b", '<html translate="no"', out, count=1, flags=re.I) if re.search(r"<html\b", out, re.I) \
        else out
    out = re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + '<meta name="google" content="notranslate">', out, count=1,
                 flags=re.I)
    js = picker_js.replace("</script", "<\\/script")
    tail = f"<script>window.DSB_PICKER={_script_json(config)};</script><script>{js}</script>"
    if re.search(r"</body>", out, re.I):
        return re.sub(r"</body>", lambda m: tail + m.group(0), out, count=1, flags=re.I)
    return out + tail


def _hint(sel: dict) -> dict:
    return {"url": sel.get("url"), "xpath": sel["xpath"], "note": f"picked: {sel.get('textPreview') or ''}"[:200]}


def _edit_hints(fixtures: Path, add: tuple[str, dict] | None = None, drop: tuple[str, dict] | None = None) -> None:
    """Add or remove one picker hint; hints written by anything else stay as they are."""
    path = fixtures / "field_hints.json"
    try:
        hints = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        hints = {}
    if not isinstance(hints, dict):
        hints = {}
    if drop and drop[1] in hints.get(drop[0], []):
        hints[drop[0]].remove(drop[1])
        if not hints[drop[0]]:
            del hints[drop[0]]
    if add and add[1] not in hints.setdefault(add[0], []):
        hints[add[0]].append(add[1])
    atomic_write_json(path, hints)


def selections(fixtures: Path) -> list[dict]:
    """The picks in fixtures/selections.jsonl, oldest first, each with an id (picks saved before ids existed get
    a stable one from their content)."""
    out = []
    try:
        lines = (Path(fixtures) / "selections.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            sel = json.loads(line)
        except ValueError:
            continue
        if isinstance(sel, dict) and sel.get("xpath"):
            sel.setdefault("id", hashlib.sha1(line.encode("utf-8")).hexdigest()[:12])
            out.append(sel)
    return out


def _save(fixtures: Path, sels: list[dict]) -> None:
    from dsb.workspace import atomic_write
    atomic_write(Path(fixtures) / "selections.jsonl", "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in sels))


def record_selection(fixtures: Path, sel: dict) -> dict:
    """Append one selection; a named field also gets a hint in field_hints.json."""
    fixtures = Path(fixtures)
    entry = {"id": secrets.token_hex(6), **sel, "at": now_iso()}
    with _lock:
        with open(fixtures / "selections.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        field = (sel.get("field") or "").strip()
        if field:
            _edit_hints(fixtures, add=(field, _hint(sel)))
    return entry


def rename_selection(fixtures: Path, sel_id: str, field: str | None) -> dict | None:
    """Name (or unname) one pick; its picker hint moves with it. None when there is no such pick."""
    fixtures = Path(fixtures)
    with _lock:
        sels = selections(fixtures)
        sel = next((s for s in sels if s["id"] == sel_id), None)
        if sel is None:
            return None
        old = (sel.get("field") or "").strip()
        sel["field"] = (field or "").strip() or None
        _save(fixtures, sels)
        _edit_hints(fixtures, add=(sel["field"], _hint(sel)) if sel["field"] else None,
                    drop=(old, _hint(sel)) if old and old != sel["field"] else None)
    return sel


def delete_selection(fixtures: Path, sel_id: str) -> bool:
    fixtures = Path(fixtures)
    with _lock:
        sels = selections(fixtures)
        sel = next((s for s in sels if s["id"] == sel_id), None)
        if sel is None:
            return False
        _save(fixtures, [s for s in sels if s is not sel])
        if (sel.get("field") or "").strip():
            _edit_hints(fixtures, drop=(sel["field"].strip(), _hint(sel)))
    return True


def _clean(body: dict) -> dict | None:
    if not isinstance(body, dict) or not isinstance(body.get("xpath"), str) or not body["xpath"].strip():
        return None
    keep = ("stem", "url", "field", "xpath", "selector", "tagName", "textPreview", "suggestedName", "isRepeatable",
            "type", "repeated")
    out = {k: body.get(k) for k in keep if k in body}
    if out.get("type") not in (None, *TYPES) or not isinstance(out.get("repeated", False), bool):
        return None
    if not _field_ok(out.get("field")):
        return None
    for k, v in out.items():
        if isinstance(v, str):
            out[k] = v[:2000]
        elif not isinstance(v, (bool, int, float, type(None))):
            out[k] = None
    return out


def _field_ok(field) -> bool:  # empty, or a field path: price, offers[].price, size.eu
    return not field or (isinstance(field, str) and bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\[\]]{0,99}", field)))


class PickerServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        super().__init__(address, handler)
        self.picker_id = secrets.token_hex(16)
        self.finished = threading.Event()
        self.edit_lock = threading.Lock()
        self.outcome = "waiting"
        self.final_picks = []


def make_server(source_dir: Path, stem: str, port: int = 0, field: str | None = None, root: Path | None = None):
    """(server, url) for a fixture; the caller runs serve_forever() and shutdown(). With root, a pick whose files
    lead through a symlink outside root is refused (the picks arrive long after lab.pick checked them)."""
    from dsb.crawl import templates_dir
    from dsb.web_assets import brand_assets

    sd = Path(source_dir)
    fixtures = sd / "fixtures"
    url_of = {v.get("page_stem"): u for u, v in load_url_map(sd).items() if isinstance(v, dict)}
    picker_js = (templates_dir() / "picker" / "picker.js").read_text(encoding="utf-8")
    assets = brand_assets()

    def schema_fields() -> list[str]:  # the dataset's field names, offered when naming a pick
        try:
            from dsb.parser import schema_prep
            return list(schema_prep.load_dataset_schema(sd).get("properties") or {})
        except Exception:  # no schema yet: the picker is how one gets started
            return []

    def stems() -> list[str]:
        found = {m.group(1) for p in fixtures.glob("page_*.html.gz") if (m := re.match(r"(page_\d+)", p.name))}
        return sorted(found, key=lambda s: int(s.split("_")[1]))

    def page(name: str, fld: str | None, focus: str | None) -> bytes | None:
        if not re.fullmatch(r"page_\d+", name or ""):
            return None
        rendered = read_fixture(sd, name, "rendered")
        html = rendered or read_fixture(sd, name, "raw")
        if html is None:
            return None
        page_url = url_of.get(name, "")
        cfg = {"outcome": server.outcome, "stem": name, "url": page_url, "rendered": rendered is not None, "schema_fields": schema_fields(),
               "pages": [{"stem": s, "url": url_of.get(s, "")} for s in stems()],
               "highlight": [s["xpath"] for s in selections(fixtures) if s.get("stem") == name],
               **({"field": fld} if fld else {}), **({"focus": focus} if focus else {})}
        return prepare(html, page_url, cfg, picker_js).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            host = f"http://{self.server.server_address[0]}:{self.server.server_address[1]}"
            return not origin or origin in (host, host.replace("127.0.0.1", "localhost"))

        def _refused(self) -> bool:
            if not self._same_origin():
                self._send(403, b'{"error":"cross-origin request refused"}')
                return True
            if root is not None and escapes(root, *(fixtures / f for f in PICK_FILES)) is not None:
                self._send(403, b'{"error":"the fixtures folder leads outside the workspace: nothing was saved"}')
                return True
            return False

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                return None
            try:
                return json.loads(self.rfile.read(length))
            except ValueError:
                return None

        def do_DELETE(self):
            m = re.fullmatch(r"/selections/([0-9a-f]{1,32})", urlparse(self.path).path)
            if not m:
                return self._send(404, b'{"error":"not found"}')
            if self._refused():
                return
            with server.edit_lock:
                if server.finished.is_set():
                    return self._send(409, b'{"error":"picker closed"}')
                deleted = delete_selection(fixtures, m.group(1))
            if not deleted:
                return self._send(404, b'{"error":"no such selection"}')
            self._send(200, b'{"ok":true}')

        def do_GET(self):
            q = urlparse(self.path)
            if q.path in assets:
                kind, content = assets[q.path]
                return self._send(200, content, kind)
            if q.path == "/selections":
                return self._send(200, json.dumps(selections(fixtures), ensure_ascii=False).encode("utf-8"))
            if q.path not in ("/", "/index.html"):
                return self._send(404, b'{"error":"not found"}')
            args = parse_qs(q.query)
            body = page(args.get("stem", [stem])[0], args.get("field", [field])[0], args.get("focus", [None])[0])
            if body is None:
                return self._send(404, b'{"error":"no such fixture"}')
            self._send(200, body, "text/html; charset=utf-8")

        def do_POST(self):
            path = urlparse(self.path).path
            m = re.fullmatch(r"/selections/([0-9a-f]{1,32})", path)
            if path not in ("/select", "/done", "/stop") and not m:
                return self._send(404, b'{"error":"not found"}')
            if self._refused():
                return
            if path in ("/done", "/stop"):
                outcome = "done" if path == "/done" else "stopped"
                with server.edit_lock:
                    if server.finished.is_set() and server.outcome != outcome:
                        return self._send(409, b'{"error":"picker already closed"}')
                    if outcome == "done" and not server.finished.is_set():
                        with _lock:
                            server.final_picks = selections(fixtures)
                    server.outcome = outcome
                    server.finished.set()
                return self._send(200, json.dumps({"outcome": outcome}).encode())
            body = self._body()
            with server.edit_lock:
                if server.finished.is_set():
                    return self._send(409, b'{"error":"picker closed"}')
                return self._select(m, body)

        def _select(self, m, body):
            if m:  # rename: {field}
                if not isinstance(body, dict) or not _field_ok(body.get("field")):
                    return self._send(400, b'{"error":"expected {field}"}')
                sel = rename_selection(fixtures, m.group(1), body.get("field"))
                if sel is None:
                    return self._send(404, b'{"error":"no such selection"}')
                return self._send(200, json.dumps({"ok": True, "selection": sel}, ensure_ascii=False).encode())
            if body is None:
                return self._send(413, b'{"error":"body too large, empty or not JSON"}')
            sel = _clean(body)
            if sel is None:
                return self._send(400, b'{"error":"expected {xpath, field?, ...}"}')
            entry = record_selection(fixtures, sel)
            self._send(200, json.dumps({"ok": True, "selection": entry}, ensure_ascii=False).encode())

    server = PickerServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}/?stem={stem}" + (f"&field={field}" if field else "")
    return server, url


_running: dict[tuple[Path, str | None], PickerServer] = {}
_running_lock = threading.Lock()


def current_server(ws, ds: str, src: str) -> PickerServer | None:
    return _running.get((ws.source_dir(ds, src).resolve(), ws.session))


def no_local_browser() -> str | None:
    """Why no browser the user can see exists here (ssh, no_display, console_browser, no_browser), else None.
    webbrowser.open starts a text browser such as lynx on the server's own terminal and waits for it to exit
    (CPython 3.14.7 webbrowser.py GenericBrowser), so such a session is never opened."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return "ssh"
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "no_display"
    try:
        words = str(getattr(webbrowser.get(), "name", "") or "").split()
    except webbrowser.Error:
        return "no_browser"
    return "console_browser" if words and os.path.basename(words[0]).lower() in CONSOLE_BROWSERS else None


def open_in_browser(url: str) -> bool:
    """Open the picker in the user's browser; False where none can be started (SSH, no display, text browser)."""
    if no_local_browser():
        return False
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:  # a broken browser setup must not stop the picker: the URL is printed anyway
        return False


def ssh_tunnel(url: str) -> str:
    """`ssh -L` line for the picker's port. The host is the SSH_CONNECTION server address only when that is a public
    one (a private address may be a NAT or VPN side the user never types); otherwise `<host>`."""
    port = urlparse(url).port
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        user = "<user>"
    host = "<host>"
    parts = os.environ.get("SSH_CONNECTION", "").split()
    if len(parts) == 4:
        try:
            host = parts[2] if ipaddress.ip_address(parts[2]).is_global else host
        except ValueError:
            pass
    return f"ssh -L {port}:127.0.0.1:{port} {user}@{host}"


def unopened_help(url: str | None) -> dict:
    """Offer text selection immediately and keep the optional browser route when available."""
    why = no_local_browser() if url else "server_unavailable"
    return {"tell_user": "Choose the values you want by number from the saved page.",
            "why_not_opened": why or "browser_open_failed",
            "ssh_command": ssh_tunnel(url) if url and why == "ssh" else None}


def _xpath(el) -> str:  # the form picker.js records: an index only where same-tag siblings exist
    parts = []
    while el is not None:
        parent = el.getparent()
        same = [c for c in parent if c.tag == el.tag] if parent is not None else [el]
        parts.append(el.tag + (f"[{same.index(el) + 1}]" if len(same) > 1 else ""))
        el = parent
    return "/" + "/".join(reversed(parts))


def _text(el) -> str:
    return " ".join(el.text_content().split())


def candidates(html: str, fragments: list[str], limit: int = MAX_CANDIDATES) -> list[dict]:
    """[{n, xpath, text}]: for each text fragment (case-insensitive; "" lists the page's text elements), the deepest
    elements whose text contains it, in page order, numbered across all fragments, at most `limit`."""
    tree = H._tree(html)
    if tree is None:
        return []
    shown = tree.xpath("//*[not(ancestor-or-self::*[self::head or self::script or self::style or self::noscript "
                       "or self::template])]")
    texts = {el: _text(el).lower() for el in shown}
    out: list[dict] = []
    for frag in (f.strip().lower() for f in fragments):
        for el in shown:
            if texts[el] and frag in texts[el] and not any(texts.get(c) and frag in texts[c] for c in el):
                xp = _xpath(el)
                if all(o["xpath"] != xp for o in out):
                    out.append({"n": len(out) + 1, "xpath": xp, "text": _text(el)[:80]})
                    if len(out) >= limit:
                        return out
    return out


def chat_pick(html: str, pick: dict, stem: str, url: str | None) -> dict | None:
    """The selection a click on pick["xpath"] would have posted, built from the saved page; None when that XPath
    matches no element there."""
    tree = H._tree(html)
    try:
        found = tree.xpath(pick["xpath"]) if tree is not None else None
    except etree.XPathError:
        return None
    el = next((e for e in found if isinstance(getattr(e, "tag", None), str)), None) if isinstance(found, list) else None
    if el is None:
        return None
    text = _text(el)
    name = el.get("aria-label") or text[:80] or el.get("class") or el.tag
    return {"stem": pick.get("stem") or stem, "url": url, "xpath": pick["xpath"], "selector": pick["xpath"],
            "tagName": el.tag, "textPreview": text[:300],
            "suggestedName": re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or el.tag,
            "isRepeatable": el.getparent() is not None and len(el.getparent()) > 1,
            **{k: pick[k] for k in ("field", "type", "repeated") if k in pick}}


def serve(ws, ds: str, src: str, stem: str, port: int = 0, field: str | None = None, block: bool = False,
          open_browser: bool = False, reopen: bool = False) -> str:
    """Serve a picker for this conversation and source. A new opening after Done gets a fresh listener."""
    sd = ws.source_dir(ds, src)
    if block:
        server, url = make_server(sd, stem, port, field, root=ws.root)
        with server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            print(f"Picker running at {url} (click Done to finish)", flush=True)
            try:
                if open_browser:
                    open_in_browser(url)
                server.finished.wait()
            except KeyboardInterrupt:
                pass
            finally:
                server.shutdown()
        return url

    key = (sd.resolve(), ws.session)
    with _running_lock:
        server = _running.get(key)
        if server is None or ((open_browser or reopen) and server.finished.is_set()):
            old = server
            server, url = make_server(sd, stem, port, field, root=ws.root)
            _running[key] = server
            threading.Thread(target=server.serve_forever, daemon=True).start()
            if old is not None:
                old.shutdown()
                old.server_close()
        else:
            url = f"http://127.0.0.1:{server.server_port}/?stem={stem}" + (f"&field={field}" if field else "")
    if open_browser:
        open_in_browser(url)
    return url
