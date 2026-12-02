"""MCP server `net`: everything that calls the Oxylabs Web API. Holds the session key or inherited credentials.
Generated code gets the key through its own subprocess environment.

Nothing here asks the user: a run starts from its estimate, and the QA repairs stay inside the run's QA allowance,
a silent cap (continue_run refuses a repair beyond it)."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import shlex
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import anyio
import httpx
from mcp import types
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr

from dsb import creds, ledger
from dsb.mcp_lab import (LIMIT, READS, RUNS_CODE, EngineServer, bind_workspace, bound_codex_root, check_name, compact,
                         contained, fundamental, mod, qa_checkpoint, refresh_mirror, source_dir, workspace)
from dsb.workspace import atomic_write_json, now_iso, setting

FETCH_MODES = ("explore", "fixture", "single")
MAX_URLS_PER_CALL = 25  # every URL's outcome must fit one result (see _fit_rows)
MAX_TEST_URLS = 25
QA_MODES = ("auto", "checks", "off")
COST_KEYS = ("units", "per_url_units", "qa_units", "remediation_spend", "spent", "allowance")
QA_ALLOWANCE_PCT = 10  # QA repairs may add this share of the run's own requests, and no more
EXEC_OUTPUT = 6000
EXEC_MAX_REQUESTS = 200  # per scraper.py process: a runaway guard for arbitrary code, not a spend limit
_SECRET_PREFIXES = ("DSB_", "WSA_", "RTC_", "OXYLABS_", "OXY_")
ENDPOINT = re.compile(r"^[a-z0-9_-]+(/[a-z0-9_-]+){0,3}$")  # a Web API target path, e.g. amazon/product
FREE_READS = types.ToolAnnotations(readOnlyHint=True, openWorldHint=True)
SPENDS = types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
SPENDS_REWRITES = types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
_session_key: tuple[Path, creds.WebApiCreds] | None = None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _project_or_session_credential() -> creds.WebApiCreds | None:
    if _session_key and _session_key[0] == workspace().session_dir:
        return _session_key[1]
    if root := bound_codex_root():
        return creds.project_key(root)
    return None


def _creds() -> creds.WebApiCreds:
    if credential := _project_or_session_credential():
        return credential
    try:
        return creds.load_webapi_creds()
    except creds.MissingCredentials as e:
        raise ToolError(str(e)) from e


def _dsb(args: str) -> str:
    """A terminal command for the CLI wrapper: scripts/gather lives in the plugin directory, not in the user's repo."""
    root = Path(os.environ.get("CLAUDE_PLUGIN_ROOT") or Path(__file__).resolve().parents[3])
    return f"`{shlex.quote(str(root / 'scripts' / 'gather'))} {args}`"


def _client(c: creds.WebApiCreds):
    from dsb.providers.webapi import WebApiClient

    conc = setting("max_concurrency", workspace()) or 8  # the terminal fallback has no env: the mirrored value
    return WebApiClient(c, concurrency=max(1, min(conc, 100)))


def _require_source(ws, ds: str, src: str) -> Path:
    sd = source_dir(ws, ds, src)
    if not (sd / "source.yaml").is_file():
        raise ToolError(f"{sd}/source.yaml is missing; add the source with /gather:source add")
    return sd


def _redacted(text: str, c: creds.WebApiCreds | None) -> str:
    return creds.redact(text or "", c or (_session_key[1] if _session_key else None))


def _record_key_fingerprint(c: creds.WebApiCreds) -> None:
    """Let the offline export scanner detect the key using only a salted hash."""
    if data := creds._val(os.environ, "DSB_PLUGIN_DATA"):
        try:
            creds.write_fingerprints(c, data)
        except OSError:
            pass


def _subprocess_env(c: creds.WebApiCreds) -> dict:
    """The Web API key and base URL, never the engine's other DSB_* settings: exec runs whatever command it is
    given."""
    from dsb.providers.webapi import client_tag

    env = {k: v for k, v in os.environ.items() if not k.startswith(_SECRET_PREFIXES)}
    env.update(creds.creds_env(c))
    env["DSB_USER_AGENT"] = client_tag()
    if os.environ.get("OXYLABS_BASE_URL"):
        env["OXYLABS_BASE_URL"] = os.environ["OXYLABS_BASE_URL"]
    # `python` in a command resolves to the engine interpreter (it has httpx, lxml, bs4).
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _tail(text: str, limit: int = EXEC_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    head = limit // 5
    return text[:head] + f"\n…[{len(text) - limit} chars omitted]…\n" + text[-(limit - head):]


def _fit_rows(rows: list[dict], extra: dict) -> list[dict]:
    """compact() keeps only the first rows of a long list, hiding the later outcomes. Shrink the ok rows instead,
    in steps (full, then without digest, then url + status + stem); failed rows stay complete."""
    stages = (lambda r: r,
              lambda r: {k: v for k, v in r.items() if k not in ("digest", "link_groups", "pagination")},
              lambda r: {k: r[k] for k in ("url", "status", "stem", "kind", "total", "matched") if r.get(k) is not None})
    note = {"note": "ok rows are shortened to fit; read a page with lab.page(stem_or_url=<url or stem>)"}
    for shrink in stages:
        out = [shrink(r) if r.get("status") == "ok" and not (r.get("error") or r.get("digest_error")) else r
               for r in rows]
        if len(json.dumps({"results": out, **extra, **note}, ensure_ascii=False, default=str)) <= LIMIT:
            break
    if out != rows:
        extra.update(note)
    return out


async def _call(fn, *args, **kwargs):
    """Await an async engine function, or run a sync one in a worker thread."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))


# ---------------------------------------------------------------------------
# the server
# ---------------------------------------------------------------------------

mcp = EngineServer("net", instructions=(
    "Gather network tools (Oxylabs Web API). None of them asks the user anything. The Web API has no XHR "
    "capture, browser instructions or custom headers/cookies: find the data in the page's HTML, its embedded JSON "
    "or an API URL fetched through the Web API. Never substitute a browser (Playwright, claude-in-chrome or a "
    "local one)."))


@mcp.tool(annotations=READS)
def set_workspace(path: str, session_id: str | None = None) -> str:
    """Bind this server to the project folder and agent session, as lab.set_workspace does."""
    global _session_key

    previous = Path.cwd()
    binding = bind_workspace(path, session_id)
    if Path(binding["cwd"]) != previous or (_session_key and _session_key[0] != Path(binding["session_dir"])):
        _session_key = None
    return compact(binding)


@mcp.tool(annotations=SPENDS_REWRITES)
async def fetch(dataset: str, source: str, urls: list[str], mode: str, png: bool = False, force: bool = False,
                ctx: Context | None = None, view: Literal["full", "discovery"] = "full", location_contains: str = "") -> str:
    """Fetch pages with the source's fetch profile. mode: explore (digest; renders once when thin; the HTML is
    cached uncompressed at cache_path, so Grep works), fixture (stores raw and rendered HTML as page_N), single (no
    escalation; also how an API URL found in a page is replayed into the cache). A png screenshot lands at
    png_path. force bypasses the cache and refetches a fixture into its existing page_N (later stages go stale).
    For exploration use view="discovery": robots/sitemap location counts and three examples, or HTML link
    groups. Sitemap indexes include groups by numbered XML filename, each with its own exact count, first and
    last observed URLs in index order, and a sitemap_pattern for discovery. location_contains filters locations
    by literal substring before grouping. Use group.count for a particular shard family. Use lab.page by URL for detail."""
    if mode not in FETCH_MODES:
        raise ToolError(f"mode must be one of {FETCH_MODES}")
    if not urls or len(urls) > MAX_URLS_PER_CALL:
        raise ToolError(f"pass 1-{MAX_URLS_PER_CALL} URLs per call")
    if view == "discovery" and mode == "fixture":
        raise ToolError("Use discovery view with explore or single mode")
    if location_contains and view != "discovery":
        raise ToolError("location_contains requires discovery view")
    ws = workspace()
    sd = _require_source(ws, dataset, source)
    contained(ws, ws.state_dir / "cache", sd / "fixtures" / ".lock", sd / "fixtures" / "screenshots")
    F = mod("fetch")
    c = _creds()
    await ctx.report_progress(0, len(urls), f"fetching {len(urls)} URL(s)")
    res = await F.fetch_pages(ws, dataset, source, urls, mode=mode, client=_client(c), png=png, force=force,
                              discovery=view == "discovery", location_contains=location_contains)
    await ctx.report_progress(len(urls), len(urls), "done")
    extra: dict = {}  # _fit_rows adds its note here
    return _redacted(compact({"results": _fit_rows(res, extra), **extra}), c)


@mcp.tool(annotations=SPENDS)
async def fetch_target(dataset: str, source: str, endpoint: str, params: dict,
                       ctx: Context | None = None) -> str:
    """One Web API dedicated-scraper request, parsed JSON back (endpoint e.g. amazon/product, amazon/search,
    walmart/product, google/search, google/shopping/search; net.scrapers lists them). params: query (posted to
    the endpoint) or url (posted to its target, e.g. amazon, which picks the parser from the URL), never both; plus
    geo_location, user_agent_type, render, domain, start_page ... One page per call. The parsed JSON is saved
    under fixtures/target/ as a map.py sample."""
    if not ENDPOINT.match(endpoint or ""):
        raise ToolError(f"invalid endpoint {endpoint!r}: a Web API path like amazon/product")
    p = dict(params or {})
    if int(p.get("pages") or 1) > 1:  # one result per page: the client keeps only one of N billed pages
        raise ToolError("one page per call: pass start_page=N instead of pages")
    query, url = p.pop("query", None), p.pop("url", None)
    if bool(query) == bool(url):
        raise ToolError("params needs query or url, not both")
    if url and not str(url).startswith(("http://", "https://")):
        raise ToolError(f"params.url must be an http(s) URL (got {url!r}); pass an ID or keyword as query")
    ws = workspace()
    sd = _require_source(ws, dataset, source)
    contained(ws, sd / "fixtures" / "target")
    render = p.pop("render", None)
    c = _creds()
    client = _client(c)
    api_params = {k: v for k, v in p.items() if k not in ("geo_location", "user_agent_type")}
    if problem := (await client.check_endpoint(endpoint, str(query or url))  # free: refused before any spend
                   or await client.check_params(endpoint.split("/")[0] if url else endpoint, api_params)):
        raise ToolError(problem)
    try:
        res = await client.fetch(str(query or url), endpoint=endpoint, render=render,
                                 geo_location=p.pop("geo_location", None),
                                 user_agent_type=p.pop("user_agent_type", None), extra=p or None)
    except ValueError as e:  # build_request refusing a param
        raise ToolError(str(e)) from e
    out = {"status": res.status, "status_code": res.status_code, "job_id": res.job_id, "error": res.error}
    if res.parsed is not None:
        slug = re.sub(r"[^a-z0-9]+", "-", str(query or url).lower()).strip("-")[:50]
        digest = hashlib.sha256(json.dumps([endpoint, query or url, params], sort_keys=True,
                                           default=str).encode()).hexdigest()
        path = sd / "fixtures" / "target" / f"{slug}-{digest[:8]}.json"
        atomic_write_json(path, {"endpoint": endpoint, **({"query": query} if query else {"url": url}),
                                 "params": params, "fetched_at": now_iso(), "parsed": res.parsed}, ws.root)
        out["saved"] = str(path)
        out["parsed_preview"] = res.parsed
    return _redacted(compact(out), c)


@mcp.tool(annotations=FREE_READS)
async def scrapers(site: str | None = None, endpoint: str | None = None, ctx: Context | None = None) -> str:
    """Makes no scraping request: the Web API's dedicated scrapers, read live from GET /v1/scrapers and OPTIONS. No arguments:
    every endpoint, grouped by target. site (a URL or domain): that site's endpoints with their parameters (www.amazon.de
    -> amazon, amazon/product, amazon/search ...; youtube.com -> media/youtube/*). endpoint: its parameters (type,
    required, enum, default). A dedicated endpoint returns parsed JSON with no crawler or parser to maintain: when one
    covers the target pages, prefer kind target (or serp) to a site source."""
    c = _creds()
    client = _client(c)
    try:
        names = await client.scrapers()
        if endpoint:
            if problem := await client.check_endpoint(endpoint):
                raise ToolError(problem)
            out: dict = {"endpoint": endpoint, "params": await client.endpoint_params(endpoint)}
        elif site:
            host = (urlparse(site if "://" in site else "https://" + site).hostname or "").lower()
            labels = host.split(".")
            # the brand: the label before the TLD, or before co/com/... in a two-part suffix (amazon.co.uk)
            # shortcut: no public-suffix list, so rare suffixes (e.g. .gov.uk) can pick the wrong label
            brand = labels[-3] if len(labels) > 2 and labels[-2] in ("co", "com", "net", "org", "ne", "or") \
                else labels[-2] if len(labels) > 1 else host
            # the target segments: amazon/product -> amazon, media/youtube/metadata -> media, youtube
            hits = [n for n in names if brand in (n.split("/")[:-1] or [n])]
            out = {"site": host, "endpoints": {n: await client.endpoint_params(n) for n in hits}}  # one at a time
            if not hits:
                out["note"] = "no dedicated scraper for this site: a site source (crawler + parser) it is"
        else:
            groups: dict[str, list[str]] = {}
            for n in names:
                groups.setdefault(n.split("/")[0], []).append(n)
            out = {"targets": groups}
    except (ValueError, httpx.HTTPError) as e:  # the API's error (a rejected key, ...) or the network's
        raise ToolError(_redacted(f"Web API endpoint discovery failed: {e}", c)) from e
    return _redacted(compact(out), c)


@mcp.tool(annotations=FREE_READS)
async def check_key() -> str:
    """Makes no scraping request: check the Oxylabs Web API key with a fresh authenticated GET /v1/scrapers, never a cached
    answer, so a revoked key fails here. status: ok, missing (no key), invalid, rejected (401), not_entitled (403),
    unreachable or error. key_from: session, the project key filename, userConfig, OXYLABS_WEB_API_KEY or none. setup gives the key steps for
    this host. Never returns the key."""
    D = mod("doctor")
    try:
        credential = _project_or_session_credential()
    except creds.InvalidProjectKey as e:
        return compact({"ok": False, "status": "invalid", "key_from": e.filename, "detail": str(e),
                        "setup": creds.key_setup()})
    probe = await _call(D.probe_auth, credential=credential)
    out = {**probe, "key_from": credential.source if credential else D.creds_info()["web_api"]}
    if probe["ok"] and credential and credential.source in (creds.KEY_FILE, creds.LEGACY_KEY_FILE):
        _record_key_fingerprint(credential)
    if probe["status"] in ("missing", "rejected", "not_entitled"):
        out["setup"] = creds.key_setup()
    return _redacted(compact(out), credential)


@mcp.tool(annotations=SPENDS)
async def configure_key(api_key: SecretStr | None = None, storage: Literal["session", "file"] = "session") -> str:
    """Codex key setup. With storage=file and no key, create the project's .env.gather template and return its path.
    With an explicitly supplied key, validate before saving to the chosen destination. The default is memory for
    this session. Call check_key after the user fills in the file. No key is returned."""
    global _session_key

    if creds.plugin_host() != "codex":
        raise ToolError("configure_key is for Codex only. " + creds.key_setup())
    ws = workspace()
    if storage == "file" and api_key is None:
        path = creds.prepare_key_file(ws)
        _session_key = None
        desktop_mac = sys.platform == "darwin" and not (os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))
        editor = "open -e" if desktop_mac else "nano"
        return compact({"ok": True, "status": "file_ready", "path": str(path),
                        "edit_command": f"{editor} {shlex.quote(str(path))}"})
    value = api_key.get_secret_value().strip() if api_key is not None else ""
    if not re.fullmatch(r"[!-~]+", value):
        return compact({"ok": False, "status": "invalid", "detail": "Enter the Web API key by itself."})

    directory = Path.cwd()
    candidate = creds.WebApiCreds(value, creds.KEY_FILE if storage == "file" else "session")
    probe = await _call(mod("doctor").probe_auth, credential=candidate)
    if probe["ok"]:
        if Path.cwd() != directory or workspace().session_dir != ws.session_dir:
            raise ToolError("The workspace or session changed during key setup. Retry in the intended session.")
        if storage == "file":
            creds.prepare_key_file(ws, value)
            _session_key = None
        else:
            _session_key = (ws.session_dir, candidate)
        _record_key_fingerprint(candidate)
    return _redacted(compact({**probe, "key_from": candidate.source if probe["ok"] else "none"}), candidate)


@mcp.tool(annotations=RUNS_CODE)
async def test_parser(dataset: str, source: str, urls: list[str], render: bool | None = None,
                      ctx: Context | None = None) -> str:
    """Fetch new URLs (no fixtures written) and run parser/parser.py on them: per-URL status and coverage, per-field
    fill rates and a pass/warn/fail verdict. render overrides the pinned profile (None keeps it). To keep a URL as
    a fixture, fetch it with net.fetch(mode='fixture')."""
    if not urls or len(urls) > MAX_TEST_URLS:
        raise ToolError(f"pass 1-{MAX_TEST_URLS} URLs per call")
    ws = workspace()
    _require_source(ws, dataset, source)
    from dsb.parser import tester  # a module import: pytest would collect a bare `test_urls`

    try:
        c = _creds()
        res = await tester.test_urls(ws, dataset, source, urls, client=_client(c), render=render)
    except tester.TesterError as e:
        raise ToolError(str(e)) from e
    return _redacted(compact(res), c)


@mcp.tool(annotations=SPENDS)
async def search(query: str, geo_location: str | None = None, pages: int = 1, ctx: Context | None = None) -> str:
    """Google search through the Web API (google/search, parsed). geo_location: a country (name or ISO-2), a city
    or a postal code. Returns organic results: position, title, url, desc (and the page when pages > 1)."""
    pages = max(1, min(int(pages), 5))
    c = _creds()
    client = _client(c)
    hits = []
    # One request per page (like crawl.discover): a `pages=N` request answers with N results that the client
    # keeps only the last of.
    for page in range(1, pages + 1):
        res = await client.fetch(query, endpoint="google/search", geo_location=geo_location,
                                 extra={"start_page": page} if page > 1 else None)
        if not res.ok:
            if page == 1:
                raise ToolError(_redacted(f"search failed ({res.status}): {res.error}", c))
            break
        results = (res.parsed or {}).get("results")
        organic = (results.get("organic") or []) if isinstance(results, dict) else []
        hits += [{"pos": r.get("pos"), "title": r.get("title"), "url": r.get("url"),
                  "desc": (r.get("desc") or "")[:240], **({"page": page} if pages > 1 else {})}
                 for r in organic if isinstance(r, dict)]
    return _redacted(compact({"query": query, "results": hits}), c)


@mcp.tool(name="exec", annotations=RUNS_CODE)
async def exec_cmd(dataset: str, source: str, cmd: str, cwd: str | None = None, max_seconds: int = 600,
               ctx: Context | None = None) -> str:
    """Run generated code (e.g. `python main.py --max-pages 1 --max-urls 10`) with the Web API key in its env only.
    cwd is relative to the source dir and must stay inside the workspace (the repo root). Requests made through
    the crawler's scraper.py are counted; past 200 per scraper.py process they are refused (a runaway
    guard, not a spend limit). Output is tail-clipped and the credentials and their base64 forms are masked, but the
    command holds them and can print them in any other encoding: only run code you trust."""
    ws = workspace()
    sd = _require_source(ws, dataset, source)
    base = (sd / cwd) if cwd and not Path(cwd).is_absolute() else Path(cwd or sd)
    run_dir = base.resolve()
    # The workspace root is the user's repo: integrate smoke tests run from there.
    if not run_dir.is_relative_to(ws.root) or not run_dir.is_dir():
        raise ToolError(f"cwd {cwd!r} must be an existing directory inside the workspace {ws.root}")
    try:
        argv = shlex.split(cmd)
    except ValueError as e:
        raise ToolError(f"cannot parse cmd: {e}") from e
    if not argv:
        raise ToolError("empty cmd")
    max_seconds = max(1, min(int(max_seconds), 3600))
    c = _creds()
    # templates/crawler/scraper.py logs each Web API request here and stops at the cap; we count exactly that.
    usage_dir = ws.state_dir / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    fd, usage = tempfile.mkstemp(prefix="exec_", suffix=".jsonl", dir=usage_dir)
    os.close(fd)
    env = {**_subprocess_env(c), "DSB_WSA_USAGE_FILE": usage, "DSB_WSA_MAX_REQUESTS": str(EXEC_MAX_REQUESTS)}
    started = time.monotonic()
    try:
        try:
            proc = await asyncio.create_subprocess_exec(*argv, cwd=run_dir, env=env, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT,
                                                        stdin=asyncio.subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            raise ToolError(f"cannot start {argv[0]!r}: {e}") from e
        out, timed_out = await _communicate(proc, max_seconds)
    finally:
        metered, _ = ledger.read_usage(usage)
        Path(usage).unlink(missing_ok=True)
    return compact({"exit_code": proc.returncode, "timed_out": timed_out,
                    "seconds": round(time.monotonic() - started, 1), "cwd": str(run_dir),
                    "requests": metered["requests"],
                    "output": _tail(_redacted((out or b"").decode("utf-8", "replace"), c))})


async def _communicate(proc, max_seconds: int) -> tuple[bytes, bool]:
    """Output and timed_out; the whole process group is killed on timeout or cancellation."""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), max_seconds)
        return out, False
    except (asyncio.TimeoutError, asyncio.CancelledError) as e:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = await proc.communicate()
        if not isinstance(e, asyncio.TimeoutError):
            raise
        return out, True


@mcp.tool(annotations=RUNS_CODE)
async def crawl_test(dataset: str, source: str, max_pages: int = 3, max_urls: int = 50,
                     ctx: Context | None = None) -> str:
    """Run the source's crawler (or declarative discovery) with small limits; writes meta.json and the URL list.
    Also returns why each listing chain ended (`chains`) and, when plan.json has `expected_total` locators, the item
    total the site shows (`expected_total`, one request per locator), which full runs compare discovery with."""
    ws = workspace()
    _require_source(ws, dataset, source)
    max_pages, max_urls = max(1, min(int(max_pages), 50)), max(1, min(int(max_urls), 1000))
    c = _creds()
    res = await _call(mod("crawl").crawl_test, ws, dataset, source, max_pages, max_urls, c)
    return _redacted(compact(res), c)


def key_numbers(est: dict) -> str:
    """'30 URLs, about 1 min': how much a run covers and how long it takes, never what it costs (prices differ
    per user)."""
    src = (est.get("per_source") or {}).values()
    urls = [v["urls"] if isinstance(v.get("urls"), int) else v.get("projected_urls") for v in src]
    about = "about " if any(v.get("projected_urls") for v in src) else ""
    parts = [f"{about}{sum(urls):,} URLs" if all(isinstance(n, int) for n in urls) else "unbounded URLs"] if urls else []
    if est.get("est_seconds") is not None:
        parts.append(f"about {max(1, round(float(est['est_seconds']) / 60))} min")
    return ", ".join(parts)


def estimate_text(est: dict, lead: bool = True) -> str:
    """Human summary of an engine estimate (the CLI's `dsb run`): the key numbers, then the details."""
    def fmt(v):
        return ", ".join(f"{k} {n:,}" if isinstance(n, int) else f"{k} {n}" for k, n in v.items()) \
            if isinstance(v, dict) else str(v)
    mode, rid = est.get("mode") or "new", est.get("run_id")
    parts = [{"resume": f"mode: resume run {rid} (finished URLs are skipped)",
              "retry_failed": f"mode: retry the failed URLs of run {rid} in the same run"}.get(mode, "mode: new run")]
    if est.get("per_source"):
        parts.append("URLs: " + ", ".join(
            f"{s} {v['urls']:,}" if isinstance(v.get("urls"), int) else
            f"{s} unbounded, about {v['projected_urls']:,} expected" if v.get("projected_urls") else f"{s} unbounded (no max_urls)"
            for s, v in est["per_source"].items()) + "; rendered: " + (", ".join(
            s for s, v in est["per_source"].items() if v.get("render")) or "none"))
    parts.append(f"requests: {fmt(est.get('requests_by_kind') or {})}")
    if est.get("disk_bytes") is not None:
        mb = float(est["disk_bytes"]) / 1e6
        label = "records and raw pages" if (est.get("limits") or {}).get("keep_raw", True) else "records only"
        parts.append(f"{label} about {mb:,.1f} MB" if mb < 10 else f"{label} about {mb:,.0f} MB")
    head = key_numbers(est) if lead else ""
    return "; ".join(([head] if head else []) + parts)


def load_estimate(ws, ds: str, sources: list[str] | None, estimate_id: str) -> dict:
    if not re.match(r"^[A-Za-z0-9._-]{1,80}$", estimate_id or ""):
        raise ToolError("run needs the estimate_id returned by lab.estimate")
    path = ws.state_dir / "estimates" / f"{estimate_id}.json"
    if not path.is_file():
        raise ToolError(f"estimate {estimate_id} not found; call lab.estimate first")
    est = json.loads(path.read_text(encoding="utf-8"))
    if est.get("dataset") not in (None, ds):
        raise ToolError(f"estimate {estimate_id} is for dataset {est.get('dataset')!r}, not {ds!r}")
    if sources is not None and est.get("sources") is not None and sorted(sources) != sorted(est["sources"]):
        raise ToolError(f"sources {sources} differ from the estimate's {est['sources']}; call lab.estimate again")
    return est


@mcp.tool(annotations=RUNS_CODE)
async def run(dataset: str, estimate_id: str, keep_raw: bool | None = None, ctx: Context | None = None) -> str:
    """Full local run (discover, fetch, parse, write records) using the limits of a lab.estimate. The estimate's
    mode and sources decide what runs: a new run, a resume of a stopped run, or a retry of a run's failed URLs.
    Raw pages follow the estimate unless explicitly overridden. Returns status "not_started" with reason
    "insufficient_disk" if the workspace cannot fit the estimate. Otherwise starts at once, reports progress
    and stops when runs/<id>/STOP appears. Quality control runs in
    the estimate's limits.qa mode (auto unless it names checks or off); its repairs stay inside the run's QA allowance.
    `discovery_warnings` in the result: discovery may have stopped early although the run completed."""
    ws = workspace()
    check_name(dataset, "dataset")
    est = load_estimate(ws, dataset, None, estimate_id)
    sources = est.get("sources")
    R = mod("run")
    if active := next((r["run_id"] for r in R.list_runs(ws, dataset) if R.is_active(r)), None):
        raise ToolError(f"run {active} is still running; stop it (runs/{active}/STOP) or wait for it")
    if keep_raw is None:
        keep_raw = (est.get("limits") or {}).get("keep_raw", True)
    if shortfall := R.storage_shortfall(ws, est, keep_raw):
        return compact(shortfall)
    c = _creds()
    limits = {**(est.get("limits") or {}), "estimate_id": estimate_id, "keep_raw": keep_raw}
    qa = {"mode": "auto", **(limits["qa"] if isinstance(limits.get("qa"), dict) else {}),
          "allowance_pct": QA_ALLOWANCE_PCT}
    if qa["mode"] not in QA_MODES:
        raise ToolError(f"unknown qa mode {qa['mode']!r} in estimate {estimate_id}")
    limits["qa"] = qa
    progress_cb, pending = _progress(ctx)
    # The runner polls runs/<id>/STOP itself (the cockpit's Stop button writes it).
    run_id = await R.run(ws, dataset, sources, limits=limits, client=_client(c), progress_cb=progress_cb)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    await _call(refresh_mirror, ws)  # the cockpit's next-step suggestion moves on from the run
    out = _outcome(ws, run_id)
    out.update(mode=est.get("mode") or "new", keep_raw=keep_raw, qa=qa["mode"])
    return _redacted(compact(out), c)


@mcp.tool(annotations=RUNS_CODE)
async def continue_run(dataset: str, run_id: str, refresh_parser: bool = False, requeue_quarantined: bool = False,
                       profile: dict | None = None, ctx: Context | None = None) -> str:
    """Continue a run that QA paused (net.run or a previous continue_run returned status "paused") after its repair.
    refresh_parser re-parses the records collected so far with the current parser.py from the stored pages (no
    requests; the old records are kept for rollback); requeue_quarantined fetches the quarantined URLs again;
    profile = {render: "html" | false, user_agent_type: ...} applies to them and to the rest of the run. With none of
    the three the pause is acknowledged: the flags that caused it no longer pause the run. Asks nobody. A repair
    that would go past the run's QA allowance is refused as allowance_exceeded (nothing changed, the run stays
    paused): continue without that repair. Refused as fundamental_change, for the main agent to decide: a profile
    that changes geo_location, locale or domains, a schema or source definition that changed since the run started
    (with refresh_parser). Blocks until the run ends or pauses again."""
    ws = workspace()
    check_name(dataset, "dataset")
    R = mod("run")
    try:
        meta = R.load_run(ws, run_id)
    except R.RunError as e:
        raise ToolError(str(e)) from e
    if meta.get("dataset") != dataset:
        raise ToolError(f"run {run_id} belongs to dataset {meta.get('dataset')!r}, not {dataset!r}")
    c = _creds()
    progress_cb, pending = _progress(ctx)
    try:
        await R.continue_run(ws, run_id, client=_client(c), refresh_parser=refresh_parser,
                             requeue_quarantined=requeue_quarantined, profile=profile, progress_cb=progress_cb)
    except R.AllowanceExceeded as e:
        raise ToolError(f"allowance_exceeded: {e}; nothing changed and run {run_id} stays paused. Continue without "
                        f"it: net.continue_run(dataset={dataset!r}, run_id={run_id!r}), and say in one line which "
                        "pages or fields were left as they are.") from e
    except R.FundamentalChange as e:
        raise fundamental(e) from e
    except R.RunError as e:
        raise ToolError(str(e)) from e
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    await _call(refresh_mirror, ws)
    out = _outcome(ws, run_id)
    out.update(refresh_parser=refresh_parser, requeue_quarantined=requeue_quarantined, profile=profile)
    return _redacted(compact(out), c)


def _json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _progress(ctx: Context):
    """(callback, pending): the engine's progress calls become MCP progress notifications (await `pending` last)."""
    loop = asyncio.get_running_loop()
    pending: set = set()

    def progress_cb(*args, **kwargs):
        p = args[0] if args and isinstance(args[0], dict) else kwargs
        done = p.get("done", args[0] if args and not isinstance(args[0], dict) else 0) or 0
        total = p.get("total", args[1] if len(args) > 1 else None)
        message = p.get("message") or p.get("phase") or (args[2] if len(args) > 2 else None)
        t = loop.create_task(ctx.report_progress(float(done), float(total) if total else None, message))
        pending.add(t)
        t.add_done_callback(pending.discard)
        return t

    return progress_cb, pending


def _outcome(ws, run_id: str) -> dict:
    """What a run tool returns once the engine hands the run back: its progress, and for a run QA paused (resumable,
    never a failure) the checkpoint to work on."""
    rd = ws.state_dir / "runs" / str(run_id)
    out = {"run_id": run_id, "progress": _json(rd / "progress.json")}
    meta = _json(rd / "run.json")
    warned = {s: [f.get("detail") for f in d.get("checks") or []]
              for s, d in (meta.get("discovery") or {}).items() if isinstance(d, dict) and d.get("checks")}
    if warned:  # the run completed, yet discovery may have stopped early: the run skill puts this to the user
        out["discovery_warnings"] = warned
    pause = meta.get("pause") if meta.get("status") == "paused" else None
    if isinstance(pause, dict) and pause.get("reason") == "qa":
        out = {"status": "paused", "reason": "qa", "run_id": run_id,
               "checkpoint": qa_checkpoint(pause.get("checkpoint") or {}),
               "next": "follow the QA loop of the run skill (lab.qa status, sample, compare ...), then "
                       f"net.continue_run(dataset, run_id={run_id!r}); a terminal can only accept the flags: "
                       f"{_dsb(f'run --continue {run_id}')}", "progress": out["progress"],
               **({"discovery_warnings": warned} if warned else {})}
    return _no_units(out)


def _no_units(v):
    """v without cost figures at any depth: what a request costs differs per user, so a tool result never shows it."""
    if isinstance(v, dict):
        return {k: _no_units(x) for k, x in v.items() if k not in COST_KEYS}
    return [_no_units(x) for x in v] if isinstance(v, list) else v


def main() -> None:
    from dsb.mcp_lab import note_engine_for_sandbox

    note_engine_for_sandbox()
    try:
        _record_key_fingerprint(creds.load_webapi_creds())
    except creds.MissingCredentials:
        pass
    mcp.run()
