"""URL discovery: the crawler gate (12 checks as code), crawl tests, fixture picking and declarative discovery.

Ports crawler/router.py run_test (subprocess, OUTPUT_DIR/TEST_RUNS_DIR, JSON progress lines, meta.json),
dataset_runs/crawler_storage.py (canonical storage.py always wins), code/SKILL.md's completion gate,
TESTING.md's pagination overlap verdicts and layout_clustering/parser_seed.py's stratified quota picker.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

from dsb import ledger
from dsb.html import url_pattern
from dsb.workspace import inside

CANONICAL_FILES = ("storage.py", "scraper.py")
REQUIRED_FILES = ("main.py", "scraper.py", "storage.py", "navigation.py", "discovery_spider.py",
                  "requirements.txt", "Dockerfile")
# Markers that prove storage.py matches the sink contract (crawler_storage.py:_REQUIRED_MARKERS).
STORAGE_MARKERS = ("ChunkedUrlSink", "STORAGE_VERSION", "S3_BUCKET", "S3_PREFIX")
SKIP_PARTS = {".venv", "__pycache__", "output", "test_runs", "crawler_api_test_runs"}
DECLARATIVE = ("sitemap", "listing", "url_list", "target_search")
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "HOME", "SSL_CERT_FILE", "SSL_CERT_DIR")
LOG_TAIL = 50
STREAM_LIMIT = 1 << 20  # longest crawler output line kept
API_DECISIONS = ("use_api", "use_run_js")


class CrawlError(RuntimeError):
    pass


# ---------------------------------------------------------------------------- shared helpers


def templates_dir() -> Path:
    """The plugin's templates/: DSB_TEMPLATES_DIR, then $CLAUDE_PLUGIN_ROOT/templates, then the source tree."""
    for cand in (os.environ.get("DSB_TEMPLATES_DIR"),
                 os.environ.get("CLAUDE_PLUGIN_ROOT") and str(Path(os.environ["CLAUDE_PLUGIN_ROOT"]) / "templates"),
                 str(Path(__file__).resolve().parents[3] / "templates")):
        if cand and (Path(cand) / "crawler" / "storage.py").is_file():
            return Path(cand)
    raise CrawlError("plugin templates not found; set CLAUDE_PLUGIN_ROOT (or DSB_TEMPLATES_DIR)")


def sync_canonical(crawler_dir: Path) -> list[str]:
    """Copy the canonical storage.py/scraper.py over the crawler's copies; returns the names that changed."""
    src = templates_dir() / "crawler"
    changed = []
    for name in CANONICAL_FILES:
        dest = Path(crawler_dir) / name
        canonical = (src / name).read_bytes()
        if not dest.is_file() or dest.read_bytes() != canonical:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(canonical)
            changed.append(name)
    return changed


def crawler_files(crawler_dir: Path) -> list[Path]:
    d = Path(crawler_dir)
    return sorted(p for p in d.rglob("*") if p.is_file() and p.suffix != ".log"
                  and not (set(p.relative_to(d).parts) & SKIP_PARTS))


def crawler_hash(crawler_dir: Path) -> str | None:
    """Hash of the crawler code (test_runs/, output/ and caches excluded), so test evidence survives dev tests."""
    files = crawler_files(crawler_dir)
    if not files:
        return None
    h = hashlib.sha256()
    for p in files:
        h.update(str(p.relative_to(crawler_dir)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def pagination_overlap(urls1, urls2) -> dict:
    """Page-1 vs page-2 item overlap (TESTING.md): <10% working, 10-50% suspect, >50% broken."""
    s1, s2 = set(urls1 or []), set(urls2 or [])
    overlap = s1 & s2
    pct = len(overlap) / max(len(s1), 1) * 100
    verdict = "working" if pct < 10 else ("suspect" if pct <= 50 else "broken")
    return {"pct": round(pct, 1), "verdict": verdict, "page_1_count": len(s1), "page_2_count": len(s2),
            "overlap_count": len(overlap), "overlap_sample": sorted(overlap)[:5]}


def read_discovered(path: Path) -> list[dict]:
    """Entries of a discovered.jsonl ({"url"} plus optional "params"), deduplicated, torn lines skipped."""
    out, seen = [], set()
    if not Path(path).is_file():
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or not isinstance(d.get("url"), str):
                continue
            key = item_key(d)
            if key not in seen:
                seen.add(key)
                out.append(d)
    return out


def item_key(item: dict) -> str:
    """Identity of a discovered item: the URL (or query/ID), plus its Web API params when it has any."""
    params = item.get("params")
    return item["url"] if not params else item["url"] + " " + json.dumps(params, sort_keys=True)


def _sanitize(text: str, root: Path) -> str:
    # Port of _sanitize_log_line: hide workspace paths from logs shown to the model.
    text = text.replace(str(root), "{workspace}")
    if text.startswith("Saved ") and " to " in text:
        text = text.split(" to ", 1)[0]
    return re.sub(r"\{workspace\}\S*", "[path]", text)


async def _lines(stream):
    """Lines of a subprocess pipe. A line over STREAM_LIMIT (a \\r progress counter, a logged page) is dropped,
    not fatal: readline() raises ValueError there, and one unhandled error would get the crawler killed."""
    while True:
        try:
            line = await stream.readline()
        except ValueError:
            continue
        if not line:
            return
        yield line


async def _maybe_await(value):
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        await value


def crawler_env(creds, output_dir: Path, *, url_limit: int | None = None, base_url: str | None = None,
                concurrency: int | None = None, usage_file: Path | None = None,
                max_requests: int | None = None) -> dict:
    """Environment for a generated-crawler subprocess: an allowlist plus the Web API key, never the engine's own
    DSB_* (except the metering pair: scraper.py appends each request to DSB_WSA_USAGE_FILE and stops at
    DSB_WSA_MAX_REQUESTS requests, and DSB_USER_AGENT, the tag it sends with each request)."""
    from dsb.creds import creds_env
    from dsb.providers.webapi import client_tag

    env = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
    env.update(creds_env(creds))
    env["DSB_USER_AGENT"] = client_tag()
    env.update(OUTPUT_DIR=str(output_dir), TEST_RUNS_DIR=str(output_dir), PYTHONPATH="", PYTHONUNBUFFERED="1")
    base = base_url or os.environ.get("OXYLABS_BASE_URL")
    if base:
        env["OXYLABS_BASE_URL"] = base
    if url_limit:
        env["URL_LIMIT"] = str(url_limit)
    if concurrency:
        env["CRAWLER_CONCURRENCY"] = str(concurrency)
    if usage_file is not None:
        env["DSB_WSA_USAGE_FILE"] = str(usage_file)
    if max_requests is not None:
        env["DSB_WSA_MAX_REQUESTS"] = str(max(0, int(max_requests)))
    return env


async def run_crawler(crawler_dir: Path, output_dir: Path, *, creds, max_pages: int | None, max_urls: int | None,
                      timeout: float = 600, on_progress=None, sanitize_root: Path | None = None,
                      base_url: str | None = None, stop_check=None, usage_file: Path | None = None,
                      max_requests: int | None = None) -> dict:
    """Run `main.py` with the engine's interpreter (no venv, no pip) in its own process group, killed whole on
    timeout or stop. Returns {exit_code, timed_out, stopped, duration_ms, last_progress, log_lines, stderr_lines};
    the lines are path-sanitized and credential-redacted."""
    from dsb.creds import redact

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    env = crawler_env(creds, output_dir, url_limit=max_urls, base_url=base_url, usage_file=usage_file,
                      max_requests=max_requests)
    cmd = [sys.executable, "-s", "main.py", "--storage-type", "local"]
    if max_pages:
        cmd += ["--max-pages", str(max_pages)]
    if max_urls:
        cmd += ["--max-urls", str(max_urls)]
    root = sanitize_root or Path(crawler_dir)
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=str(crawler_dir), env=env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE, limit=STREAM_LIMIT,
                                                start_new_session=True)
    log_lines: list[str] = []
    stderr_lines: list[str] = []
    last: dict = {}

    async def read_stdout():
        async for line in _lines(proc.stdout):
            text = _sanitize(line.decode("utf-8", "replace").rstrip(), root)
            if not text:
                continue
            log_lines.append(redact(text, creds))
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if isinstance(data, dict):
                if isinstance(data.get("message"), str):
                    data["message"] = redact(data["message"], creds)
                last.update({k: data[k] for k in ("pages_fetched", "pages_total", "urls_found", "message") if k in data})
                if on_progress:
                    await _maybe_await(on_progress(data))

    async def read_stderr():
        async for line in _lines(proc.stderr):
            text = _sanitize(line.decode("utf-8", "replace").rstrip(), root)
            if text:
                stderr_lines.append(redact(text, creds))

    async def watch_stop():
        if stop_check is None:
            await asyncio.Event().wait()  # never fires
        while not stop_check():
            await asyncio.sleep(0.5)

    def kill():  # the whole group, so processes the crawler started die with it
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    readers = asyncio.gather(read_stdout(), read_stderr(), proc.wait())
    stopper = asyncio.ensure_future(watch_stop())
    timed_out = stopped = False
    try:
        done, _ = await asyncio.wait({readers, stopper}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if readers not in done:
            stopped, timed_out = stopper in done, stopper not in done
            kill()
            await readers
    finally:
        stopper.cancel()
        if proc.returncode is None:
            kill()
            await proc.wait()
    return {"exit_code": proc.returncode, "timed_out": timed_out, "stopped": stopped,
            "duration_ms": round((time.monotonic() - started) * 1000), "last_progress": last,
            "log_lines": log_lines, "stderr_lines": stderr_lines}


# ---------------------------------------------------------------------------- crawl tests


def crawl_test_cap(max_pages: int | None) -> int | None:
    """Web API requests a code crawler may make in a crawl test: max_pages plus room for one retry per page and a few
    probes (robots.txt, a sitemap), so only a runaway is cut off."""
    return 2 * max_pages + 5 if max_pages else None


def crawl_test_root(ws, src: str) -> Path:
    return ws.state_dir / "crawl_test" / src


def list_crawl_tests(ws, ds: str, src: str) -> list[dict]:
    """meta.json of every crawl test of this source, newest first."""
    root = crawl_test_root(ws, src)
    metas = []
    for d in root.glob("run_*") if root.is_dir() else []:
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("dataset") in (None, ds):
            metas.append({**meta, "dir": str(d)})
    return sorted(metas, key=lambda m: m.get("timestamp_ms") or m.get("timestamp", 0) * 1000, reverse=True)


def latest_crawl_test(ws, ds: str, src: str, ok_only: bool = True) -> dict | None:
    """The newest (successful) crawl test; never falls back to older runs silently when ok_only=False."""
    for meta in list_crawl_tests(ws, ds, src):
        if not ok_only or meta.get("ok"):
            return meta
    return None


def _target_regex(plan: dict) -> re.Pattern | None:
    """The plan's target URL pattern ('/product/<id>') as a regex, for the pattern-match count."""
    pat = (plan.get("url_patterns") or {}).get(plan.get("target_page_type") or "")
    if not isinstance(pat, str) or not pat.strip():
        return None
    parts = re.split(r"(<[^>]+>|\{[^}]+\}|\*)", pat.strip())
    rx = "".join("[^/?#]+" if re.fullmatch(r"<[^>]+>|\{[^}]+\}|\*", p) else re.escape(p) for p in parts if p)
    return re.compile(rx)


def _load_plan(sd: Path) -> dict:
    try:
        return json.loads((sd / "explore" / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _norm_url(u: str) -> str:
    p = urlparse(u)
    return f"{p.scheme}://{(p.hostname or '').lower()}{p.path.rstrip('/') or '/'}" + (f"?{p.query}" if p.query else "")


def _latest_pagination_file(crawler_dir: Path) -> dict | None:
    files = sorted((Path(crawler_dir) / "test_runs").glob("pagination_validation_*.json"))
    for p in reversed(files):
        try:
            return {**json.loads(p.read_text(encoding="utf-8")), "file": p.name}
        except (OSError, ValueError):
            continue
    return None


def crawl_stats(items: list[dict], plan: dict) -> dict:
    urls = [i["url"] for i in items]
    norm = [_norm_url(u) if u.startswith(("http://", "https://")) else u for u in urls]
    rx = _target_regex(plan)
    matches = None
    if rx:
        parts = [urlparse(u) for u in urls]
        matches = sum(1 for p in parts if rx.search(p.path + (f"?{p.query}" if p.query else "")))
    return {"urls_found": len(urls), "duplicates": len(norm) - len(set(norm)),
            "pattern": rx.pattern if rx else None, "pattern_matches": matches, "sample_urls": urls[:10]}


async def crawl_test(ws, ds: str, src: str, max_pages: int = 3, max_urls: int = 50, creds=None, *,
                     client=None, timeout: float = 600, progress_cb=None) -> dict:
    """Run the source's discovery with tiny limits and keep the evidence under
    .dataset-builder/crawl_test/<src>/run_<ts>/{meta.json, log.txt, discovered.jsonl}."""
    from dsb import spec as S
    from dsb.creds import load_webapi_creds

    sd = ws.source_dir(ds, src)
    source = S.load_source(ws, ds, src)
    strategy = (source.discovery or {}).get("strategy", "code")
    plan = _load_plan(sd)
    if strategy == "code" and not (sd / "crawler" / "main.py").is_file():  # before the run dir: no empty failed run
        raise CrawlError(f"{src}: crawler/main.py not found; generate the crawler first")
    ts_ms = int(time.time() * 1000)
    run_dir = crawl_test_root(ws, src) / f"run_{ts_ms // 1000}"
    while run_dir.exists():  # two tests within one second
        ts_ms += 1000
        run_dir = crawl_test_root(ws, src) / f"run_{ts_ms // 1000}"
    inside(ws.root, run_dir).mkdir(parents=True)
    run_dir = inside(ws.root, run_dir)
    crawler_dir = sd / "crawler"
    meta = {"timestamp": ts_ms // 1000, "timestamp_ms": ts_ms, "run_id": run_dir.name, "dataset": ds, "source": src,
            "strategy": strategy, "max_pages": max_pages, "max_urls": max_urls, "storage_type": "local",
            "exit_code": None, "duration_ms": None, "ok": False}

    def write_meta():
        from dsb.workspace import atomic_write_json
        atomic_write_json(run_dir / "meta.json", meta, ws.root)

    write_meta()
    log: list[str] = []
    pagination = None
    chains: list[dict] = []
    if strategy == "code":
        meta["synced"] = sync_canonical(crawler_dir)
        creds = creds or load_webapi_creds()
        usage = run_dir / "wsa_usage.jsonl"
        cap = crawl_test_cap(max_pages)
        try:
            res = await run_crawler(crawler_dir, run_dir, creds=creds, max_pages=max_pages, max_urls=max_urls,
                                    timeout=timeout, on_progress=progress_cb, sanitize_root=ws.root,
                                    usage_file=usage, max_requests=cap)
        finally:
            # The crawler talks to the Web API itself: count the requests scraper.py metered, even when the test is
            # cancelled.
            used, _ = ledger.read_usage(usage)
            # refused: calls turned away at the cap, so a cut-off test is not taken for a broken crawler
            meta.update(requests=used["requests"], request_cap=cap, refused=used["refused"])
            write_meta()
        # Hashed after the run: files the crawler writes beside its code (crawler.log, a cookie jar) belong to the
        # tested state, or the VERIFY check could never match the directory again.
        meta["crawler_hash"] = crawler_hash(crawler_dir)
        log = res["log_lines"] + [f"[ERR] {line}" for line in res["stderr_lines"]]
        last = res["last_progress"]
        meta.update(exit_code=res["exit_code"], duration_ms=res["duration_ms"], timed_out=res["timed_out"],
                    pages_fetched=last.get("pages_fetched"), last_message=last.get("message"))
        if res["timed_out"]:
            meta["error"] = f"crawler timed out after {timeout}s"
        elif res["exit_code"] != 0:
            meta["error"] = (res["stderr_lines"] or ["crawler exited with %s" % res["exit_code"]])[-1]
        pagination = _latest_pagination_file(crawler_dir)
        chains = read_chains(run_dir)
        meta["dropped"] = read_dropped(run_dir) or None
    elif strategy in DECLARATIVE:
        from dsb.providers.webapi import WebApiClient
        client = client or WebApiClient(creds or load_webapi_creds())
        stats: dict = {}
        started = time.monotonic()
        try:
            items = await discover(source, client, source_dir=sd, max_pages=max_pages, max_urls=max_urls, stats=stats)
            meta["exit_code"] = 0
        except Exception as e:  # keep the evidence; the report says what broke
            items, meta["exit_code"], meta["error"] = [], 1, f"{type(e).__name__}: {e}"
        meta.update(duration_ms=round((time.monotonic() - started) * 1000), pages_fetched=stats.get("pages_fetched"),
                    failures=stats.get("failures", [])[:10], pagination_loops=stats.get("loops") or None)
        with open(inside(ws.root, run_dir / "discovered.jsonl"), "w", encoding="utf-8") as f:
            for it in items:
                f.write(json.dumps(it, ensure_ascii=False) + "\n")
        if len(stats.get("pages", [])) >= 2:
            pagination = pagination_overlap(stats["pages"][0], stats["pages"][1])
        log = [json.dumps(f) for f in stats.get("failures", [])]
        chains = stats.get("chains") or []
    else:
        raise CrawlError(f"{src}: unknown discovery strategy {strategy!r}")

    items = read_discovered(run_dir / "discovered.jsonl")
    meta.update(crawl_stats(items, plan))
    meta["pagination"] = pagination
    meta["chains"] = chain_summary(chains) if chains else None
    meta["discovery_flags"] = assess(len(items), chains, capped=True) or None  # a test is always capped
    if plan.get("expected_total"):  # what the site says it has, for the run to compare discovery with
        from dsb.providers.webapi import WebApiClient
        client = client or WebApiClient(creds or load_webapi_creds())
        try:
            meta["expected_total"] = await expected_total(source, plan, client)
        except Exception as e:  # the count is a check, never a reason to fail the test
            meta["expected_total"] = {"count": None, "error": f"{type(e).__name__}: {e}"}
    meta["ok"] = meta["exit_code"] == 0 and meta["urls_found"] > 0
    if meta["exit_code"] == 0 and not meta["urls_found"]:
        meta["error"] = "discovered 0 URLs"
    from dsb.creds import redact
    log = [redact(line, creds) for line in log]  # the declarative branch builds its lines here
    for key in ("error", "failures"):  # a string, a list of {url, error}
        if meta.get(key):
            meta[key] = json.loads(redact(json.dumps(meta[key]), creds))
    inside(ws.root, run_dir / "log.txt").write_text("\n".join(log) + ("\n" if log else ""), encoding="utf-8")
    write_meta()
    return {**meta, "dir": str(run_dir), "log_tail": log[-LOG_TAIL:]}


# ---------------------------------------------------------------------------- fixture picking


def _hamilton(k: int, sizes: list[int]) -> list[int]:
    total = sum(sizes)
    if not sizes or k <= 0 or total == 0:
        return [0] * len(sizes)
    exact = [k * s / total for s in sizes]
    floors = [int(x) for x in exact]
    for j in sorted(range(len(sizes)), key=lambda i: exact[i] - floors[i], reverse=True)[:k - sum(floors)]:
        floors[j] += 1
    return floors


def _stratified(k: int, sizes: list[int]) -> list[int]:
    """parser_seed._stratified_counts: one per cluster (largest first when k < clusters), the rest proportional."""
    m = len(sizes)
    if m == 0 or k <= 0:
        return [0] * m
    if k < m:
        out = [0] * m
        for j in sorted(range(m), key=lambda i: -sizes[i])[:k]:
            out[j] = 1
        return out
    return [1 + e for e in _hamilton(k - m, sizes)]


def pick_urls(urls: list[str], n: int = 6, seed: int = 0) -> list[dict]:
    """Group by path template and pick n with the stratified quota; [{url, pattern}]."""
    groups: dict[str, list[str]] = {}
    for u in dict.fromkeys(urls):
        groups.setdefault(url_pattern(u), []).append(u)
    clusters = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    counts = _stratified(n, [len(v) for _, v in clusters])
    rng = random.Random(seed)
    pools = {pat: list(v) for pat, v in clusters}
    picks = []
    for (pat, _), want in zip(clusters, counts):
        for u in rng.sample(pools[pat], min(want, len(pools[pat]))):
            pools[pat].remove(u)
            picks.append({"url": u, "pattern": pat})
    while len(picks) < n:  # deficit: take from the largest remaining pool
        pat = max(pools, key=lambda p: len(pools[p]), default=None)
        if pat is None or not pools[pat]:
            break
        u = rng.choice(pools[pat])
        pools[pat].remove(u)
        picks.append({"url": u, "pattern": pat})
    return picks


def pick_fixtures(ws, ds: str, src: str, n: int = 6) -> list[str]:
    """Fixture candidates from the latest successful crawl test only (never stale runs)."""
    meta = latest_crawl_test(ws, ds, src)
    if meta is None:
        raise CrawlError(f"{src}: no successful crawl test; run crawl_test first")
    urls = [i["url"] for i in read_discovered(Path(meta["dir"]) / "discovered.jsonl") if not i.get("params")]
    return [p["url"] for p in pick_urls(urls, n)]


# ---------------------------------------------------------------------------- the crawler gate


def _check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


_CMP = r"(?:>=|<=|>|<|==)"


def _respects(src: str, name: str) -> bool:
    return bool(re.search(rf"\b{name}\b\s*{_CMP}|{_CMP}\s*\b{name}\b|\[[^\]]*:\s*{name}\b|\b{name}\b\s*-", src))


def _code_checks(sd: Path, ws, ds: str, src: str, disc: dict) -> list[dict]:
    cd = sd / "crawler"
    checks = []
    missing = [f for f in REQUIRED_FILES if not (cd / f).is_file()]
    checks.append(_check("files", not missing, f"missing: {', '.join(missing)}" if missing else "all 7 files present"))
    main = (cd / "main.py").read_text(encoding="utf-8", errors="replace") if (cd / "main.py").is_file() else ""
    flags = [f for f in ("--max-pages", "--max-urls", "--storage-type") if f not in main]
    has_argparse = bool(re.search(r"^\s*(import argparse|from argparse import)", main, re.M))
    checks.append(_check("argparse", has_argparse and not flags,
                         "missing " + ", ".join(flags or ["import argparse"]) if (flags or not has_argparse) else ""))
    lim = [n for n in ("max_pages", "max_urls") if not _respects(main, n)]
    checks.append(_check("limits", not lim, f"{', '.join(lim)} never bounds a loop" if lim else ""))
    prog = "json.dumps" in main and "flush=True" in main and "urls_found" in main
    checks.append(_check("progress", prog, "" if prog else "no JSON progress line with urls_found and flush=True"))

    current = crawler_hash(cd)
    ok_tests = [m for m in list_crawl_tests(ws, ds, src) if m.get("ok")]
    verified = next((m for m in ok_tests if m.get("crawler_hash") == current), None)
    checks.append(_check("verify", verified is not None,
                         f"crawl test {verified['run_id']} passed on this code" if verified else
                         "no successful crawl test on the current code; run crawl_test(max_pages=3, max_urls=50)"))

    docker = (cd / "Dockerfile").read_text(encoding="utf-8", errors="replace") if (cd / "Dockerfile").is_file() else ""
    entry = re.search(r'^\s*ENTRYPOINT\s*\[\s*"python3?"\s*,\s*"main\.py"\s*\]', docker, re.M)
    checks.append(_check("dockerfile", bool(entry), "" if entry else 'needs ENTRYPOINT ["python", "main.py"], not CMD'))

    tested = next((m for m in ok_tests if m.get("urls_found")), None)
    tests = [p for p in (cd / "test_runs").glob("test_*.json") if _real_test_result(p)]
    checks.append(_check("tests", bool(tested or tests),
                         f"crawl test {tested['run_id']} found {tested['urls_found']} URLs" if tested else
                         f"{len(tests)} test file(s)" if tests else
                         "no crawl test found URLs yet; run crawl_test(max_pages=1, max_urls=10)"))
    checks.append(_check("results", bool(ok_tests and ok_tests[0].get("urls_found")),
                         f"latest crawl test found {ok_tests[0]['urls_found']} URLs" if ok_tests else
                         "no crawl test output to show"))

    storage_ok = all((cd / n).is_file() for n in CANONICAL_FILES) and all(
        m in (cd / "storage.py").read_text(encoding="utf-8") for m in STORAGE_MARKERS)
    problems = [] if storage_ok else ["storage.py is not the canonical sink"]
    if "emit(" not in main or "finalize(" not in main:
        problems.append("main.py must stream with emit() and end with finalize(storage_type=...)")
    py = {p.name: p.read_text(encoding="utf-8", errors="replace") for p in cd.glob("*.py")}
    if any("AWS_BUCKET_NAME" in t for t in py.values()):
        problems.append("AWS_BUCKET_NAME is forbidden (S3_BUCKET + S3_PREFIX)")
    if re.search(r"open\([^)]*['\"][wa]\+?['\"]|\.write_text\(|json\.dump\(", main):
        problems.append("main.py writes files directly")
    checks.append(_check("storage", not problems, "; ".join(problems)))

    cproblems = []
    if not re.search(r"\bgather\(|create_task\(|asyncio\.Queue\(", main):
        cproblems.append("no asyncio.gather()/worker pool")
    m = re.search(r"CONCURRENCY\s*=\s*int\(\s*os\.(?:getenv|environ\.get)\(\s*['\"]CRAWLER_CONCURRENCY['\"]\s*,\s*['\"]?(\d+)",
                  main)
    if not m:
        cproblems.append('CONCURRENCY must read CRAWLER_CONCURRENCY (default 25)')
    elif int(m.group(1)) < 25:
        cproblems.append(f"CRAWLER_CONCURRENCY default {m.group(1)} is below 25")
    for name, text in py.items():
        if name in CANONICAL_FILES:
            continue
        if re.search(r"for\s+\w+\s+in\s+range\(\s*0\s*,\s*len\(", text):
            cproblems.append(f"{name}: barrier batching over a known list")
        if re.search(r"^\s*for\s+[^\n]+:\s*\n(?:[^\n]*\n)?\s*[^\n]*await\s+fetch_page\(", text, re.M):
            cproblems.append(f"{name}: sequential await in a for loop")
    checks.append(_check("concurrency", not cproblems, "; ".join(cproblems)))

    plan = _load_plan(sd)
    if (plan.get("site_info") or {}).get("javascript_required"):
        probes = sorted((cd / "test_runs").glob("api_discovery_*.json"))
        detail, ok = "test_runs/api_discovery_*.json missing", False
        if probes:
            try:
                probe = json.loads(probes[-1].read_text(encoding="utf-8"))
            except ValueError:
                probe = {}
            decision = probe.get("decision")
            ok = decision in API_DECISIONS and bool(probe.get("reason")) and bool(probe.get("evidence"))
            detail = f"decision {decision}" if ok else "decision/reason/evidence not set"
            if ok and decision == "use_api":
                api = probe.get("api_url")
                if not isinstance(api, str) or not api:
                    ok, detail = False, "decision use_api needs api_url"
                elif not _replayed(ws, ds, src, api):
                    ok, detail = False, (f"decision use_api but {api} was never fetched through the Web API: "
                                         "net.fetch(mode='single', urls=[api_url])")
                elif re.search(r"['\"]render['\"]\s*:", main):
                    ok, detail = False, "decision use_api but main.py still renders"
        checks.append(_check("api_discovery", ok, detail))
    else:
        checks.append(_check("api_discovery", True, "not needed (javascript_required is false)"))

    pag = _latest_pagination_file(cd)
    checks.append(_pagination_check(pag, "test_runs/pagination_validation_*.json missing"))
    # Warnings, so crawlers written before these existed still pass: without them an early stop goes unnoticed.
    tail = (pag or {}).get("tail")
    checks.append({**_check("pagination_tail", True, f"after the last page: {tail.get('beyond')}" if isinstance(
        tail, dict) else "the tail was not tested: fetch the last page and the page after it (TESTING.md)"),
        **({} if isinstance(tail, dict) else {"warning": True})})
    ends = any("chain_end(" in text for name, text in py.items() if name not in CANONICAL_FILES)
    checks.append({**_check("chain_ends", True, "" if ends else
                            "no storage.chain_end(): the run cannot tell a listing that stopped early from one "
                            "that finished"), **({} if ends else {"warning": True})})
    return checks


def _replayed(ws, ds: str, src: str, url: str) -> bool:
    """The API URL was fetched through the Web API (either cache variant), so the crawler's API is known to work."""
    from dsb import fetch

    return any(v["meta"].is_file() for v in fetch.cache_paths(ws, url, fetch.source_profile(ws, ds, src)).values())


def _real_test_result(path: Path) -> bool:
    """A test_<step>_<ts>.json of an older crawler (save_test_result, run through net.exec) that holds real URLs and
    is not an error."""
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        status = json.loads(text).get("status")
    except (ValueError, AttributeError):
        status = None
    return status != "error" and bool(re.search(r"https?://", text))


def _pagination_check(pag: dict | None, missing: str) -> dict:
    if not pag:
        return _check("pagination", False, missing)
    verdict = pag.get("verdict")
    pct = pag.get("overlap_pct", pag.get("pct"))
    if verdict == "working":
        return _check("pagination", True, f"working ({pct}% overlap)")
    if verdict == "suspect":
        return {**_check("pagination", True, f"suspect ({pct}% overlap): the user must decide"), "warning": True}
    return _check("pagination", False, f"{verdict} ({pct}% overlap): do not ship")


def _declarative_checks(sd: Path, ws, ds: str, src: str, disc: dict) -> list[dict]:
    strategy = disc.get("strategy")
    need = {"sitemap": ("sitemaps",), "listing": ("entry_points", "item_selector"),
            "target_search": ("endpoint", "queries")}.get(strategy, ())
    missing = [k for k in need if not disc.get(k)]
    if strategy == "url_list" and not (disc.get("file") or disc.get("urls") or disc.get("queries")):
        missing.append("file|urls|queries")
    checks = [_check("discovery_spec", not missing, f"missing {', '.join(missing)}" if missing else strategy)]
    latest = latest_crawl_test(ws, ds, src)
    checks.append(_check("verify", latest is not None,
                         f"crawl test {latest['run_id']} found {latest.get('urls_found')} URLs" if latest else
                         "no successful crawl test; run crawl_test"))
    if strategy == "listing" and disc.get("next_selector"):
        checks.append(_pagination_check((latest or {}).get("pagination"), "no pagination evidence in the crawl test"))
    return checks


def check_crawler(ws, ds: str, src: str) -> dict:
    """The crawler completion gate as code. Re-copies the canonical storage.py/scraper.py first."""
    from dsb import spec as S

    sd = ws.source_dir(ds, src)
    disc = S.load_source(ws, ds, src).discovery or {}
    strategy = disc.get("strategy", "code")
    if strategy == "code":
        synced = sync_canonical(sd / "crawler") if (sd / "crawler").is_dir() else []
        checks = _code_checks(sd, ws, ds, src, disc)
    else:
        synced, checks = [], _declarative_checks(sd, ws, ds, src, disc)
    return {"passed": all(c["ok"] for c in checks), "strategy": strategy, "synced": synced, "checks": checks}


# ---------------------------------------------------------------------------- declarative discovery


def _profile_kwargs(spec) -> dict:
    p = spec.fetch
    return dict(render="html" if p.render == "html" else None, geo_location=p.geo_location,
                user_agent_type=p.user_agent_type)


def _xpath_values(html_text: str, xpath: str, base: str) -> list[str]:
    from lxml import html as lxml_html

    try:  # huge_tree: lxml's default limits silently drop everything after a deep nest or a 10 MB text node
        tree = lxml_html.fromstring(html_text, parser=lxml_html.HTMLParser(huge_tree=True))
    except (ValueError, TypeError) as e:
        raise CrawlError(f"unparsable page {base}: {e}")
    out = []
    for v in tree.xpath(xpath):
        if hasattr(v, "get"):
            v = v.get("href") or v.get("data-href") or v.text_content()
        v = str(v).strip()
        if v:
            try:
                out.append(urljoin(base, v))
            except ValueError:  # a malformed bracketed host ('https://host]') must not sink the whole listing page
                continue
    return out


def _sitemap_locs(text: str) -> tuple[list[str], bool]:
    """(locations, is_index) of a sitemap or sitemap index."""
    from lxml import etree

    try:
        root = etree.fromstring(text.encode("utf-8"), parser=etree.XMLParser(recover=True, resolve_entities=False,
                                                                            no_network=True))
    except etree.XMLSyntaxError:
        return [], False
    if root is None:
        return [], False
    name = etree.QName(root)
    if name.localname not in ("sitemapindex", "urlset"):
        return [], False
    is_index = name.localname == "sitemapindex"
    ns = "{%s}" % name.namespace if name.namespace else ""
    entry = "sitemap" if is_index else "url"
    locs = ((e.text or "").strip() for e in root.iterfind(f"{ns}{entry}/{ns}loc"))
    return [u for u in locs if u], is_index


def _is_sitemap(text: str) -> bool:
    """A <urlset> or <sitemapindex> document, not an HTML page answering for a sitemap URL."""
    from lxml import etree

    try:
        root = etree.fromstring(text.encode("utf-8"), parser=etree.XMLParser(recover=True, resolve_entities=False,
                                                                            no_network=True))
    except (etree.XMLSyntaxError, ValueError):
        return False
    return root is not None and isinstance(root.tag, str) and etree.QName(root).localname in ("urlset", "sitemapindex")


def gz_sibling(url: str) -> str:
    """sitemap.xml.gz -> sitemap.xml (also .gzip)."""
    p = urlparse(url)
    return p._replace(path=re.sub(r"\.gz(ip)?$", "", p.path, flags=re.I)).geturl()


async def read_sitemap(url: str, fetch):
    """(FetchResult, via) of a sitemap; fetch(url) is the caller's Web API fetch. The Web API has no binary output, so
    a .gz sitemap is read through its uncompressed sibling (via "sibling", one plain request, kept only when it is a
    sitemap), else a failed result that says what to do."""
    from dsb.providers.webapi import FetchResult, binary_url

    if not binary_url(url):
        return await fetch(url), None
    sibling = gz_sibling(url)
    res = await fetch(sibling)
    if res.ok and res.html and _is_sitemap(res.html):
        return res, "sibling"
    return FetchResult("failed", error=f"compressed (.gz) sitemap is not readable through the Web API; no "
                                       f"uncompressed copy at {sibling}; use listing discovery"), None


def _organic_ids(parsed) -> list[str]:
    """Item IDs/URLs from a parsed Web API search result (organic results; ASIN when present)."""
    out = []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "organic" and isinstance(v, list):
                    for it in v:
                        if isinstance(it, dict):
                            ident = it.get("asin") or it.get("product_id") or it.get("url")
                            if isinstance(ident, str) and ident:
                                out.append(ident)
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(parsed)
    return out


def _read_log(path: Path | None) -> list[dict]:
    out = []
    if path is not None and path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue  # torn last line: that page is fetched again
            if isinstance(d, dict):
                out.append(d)
    return out


async def discover(spec, client, *, source_dir: Path | None = None, max_pages: int | None = None,
                   max_urls: int | None = None, stats: dict | None = None, on_item=None,
                   log_path: Path | None = None, known=()) -> list[dict]:
    """Declarative discovery (sitemap | listing | url_list | target_search) -> [{url, params?}].
    stats (optional dict) receives pages_fetched, failures, for listings the first two pages' items, `loops`:
    the listing chains stopped because a page added no item the chain had not listed already (a site that keeps a
    next link past its last page), and `chains`: why each listing chain ended ({entry, reason, pages, last_url,
    next_url}, reasons as storage.chain_end). A chain also ends at a page without items. A page that would end its
    chain early (failed, empty, nothing new, or a full page without a next link) is read a second time first.
    log_path makes it resumable: every page fetched (listing page, sitemap, search page) appends one JSON line, and
    a later call with the same log carries on where the last one stopped instead of starting over. `known` items
    (found by earlier calls) count against max_urls and are returned, but never passed to on_item again."""
    disc = spec.discovery or {}
    strategy = disc.get("strategy")
    stats = stats if stats is not None else {}
    log = _read_log(log_path)
    stats["pages_fetched"] = stats.get("pages_fetched", 0) + len(log)
    stats.setdefault("failures", [])
    stats.setdefault("pages", [])
    stats.setdefault("loops", [])
    stats.setdefault("chains", [])
    stats["loops"] += [e["loop"] for e in log if isinstance(e.get("loop"), dict)]
    items: dict[str, dict] = {item_key(i): i for i in known}

    def full() -> bool:
        return bool(max_urls) and len(items) >= max_urls

    def pages_done() -> bool:  # max_pages read (earlier calls of a resumed discovery included)
        return bool(max_pages) and stats["pages_fetched"] >= max_pages

    def add(item: dict) -> None:
        if not full() and item_key(item) not in items:
            items[item_key(item)] = item
            if on_item:
                on_item(item)

    def logged(entry: dict) -> None:
        if log_path is not None:  # after the page's items went to on_item: a crash in between refetches the page
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def keep_pages(pair: list) -> None:
        # Pagination evidence is page 1 vs page 2 of ONE entry point/query; first pages of different ones always
        # look disjoint, which would certify a next_selector that never matches.
        if len(pair) == 2 and not stats["pages"]:
            stats["pages"] = pair

    async def get(url, **kw):
        stats["pages_fetched"] += 1
        res = await client.fetch(url, **kw)
        if not res.ok:
            stats["failures"].append({"url": url, "status": res.status, "error": res.error})
        if res.status in ("auth", "quota"):
            raise CrawlError(res.error or res.status)
        return res

    if strategy == "url_list":
        entries: list[dict] = []
        if disc.get("file"):
            path = Path(source_dir or ".") / disc["file"]
            entries += [{"url": ln.strip()} for ln in path.read_text(encoding="utf-8").splitlines()
                        if ln.strip() and not ln.lstrip().startswith("#")]
        entries += [{"url": u} for u in disc.get("urls") or [] if isinstance(u, str) and u.strip()]
        pages = int(disc.get("pages") or 1)
        for q in disc.get("queries") or []:
            for p in range(1, pages + 1):
                entries.append({"url": q, "params": {"start_page": p}} if pages > 1 else {"url": q})
        for e in entries:
            add(e)
    elif strategy == "sitemap":
        rx = re.compile(disc["url_pattern"]) if disc.get("url_pattern") else None
        seeds = set(disc.get("sitemaps") or [])
        pattern = disc.get("sitemap_pattern")
        child_rx = re.compile(re.escape(pattern).replace(r"\{n\}", "[0-9]+")) if pattern else None

        def children(index, locs):
            if child_rx and index in seeds:
                return [u for u in locs if child_rx.fullmatch(u)]
            return locs

        queue, seen = list(disc.get("sitemaps") or []), set()
        for e in log:  # resumed: what was read is done, the children of a read index are still to do
            if e.get("kind") == "sitemap":
                seen.add(e["url"])
                queue.extend(children(e["url"], e.get("children") or []))
        kw = _profile_kwargs(spec)
        kw["render"] = None  # sitemaps are XML: never rendered
        while queue and not full() and not pages_done():
            sm = queue.pop(0)
            if sm in seen:
                continue
            seen.add(sm)
            res, via = await read_sitemap(sm, lambda u: get(u, **kw))
            if not res.ok and gz_sibling(sm) != sm:  # the ladder's own verdict; get() logged the requests' failures
                stats["failures"].append({"url": sm, "status": res.status, "error": res.error})
            if not res.ok or not res.html:
                continue
            locs, is_index = _sitemap_locs(res.html)
            if is_index:
                locs = children(sm, locs)
                if child_rx and sm in seeds and not locs:
                    stats["failures"].append({"url": sm, "status": "unmatched", "error": "no children match sitemap_pattern"})
                queue.extend(u for u in locs if u not in seen)
            else:
                for u in locs:
                    if rx is None or rx.search(u):
                        add({"url": u})
            logged({"kind": "sitemap", "url": sm, "children": locs if is_index else [], **({"via": via} if via else {})})
    elif strategy == "listing":
        kw = _profile_kwargs(spec)
        chains: dict[str, dict] = {}
        for e in log:
            if e.get("kind") == "listing":
                c = chains.setdefault(e["entry"], {"visited": set(), "seen": set(), "size": 0, "pages": 0})
                c["visited"].add(e["url"])
                c["seen"].update(e.get("items") or [])
                c["size"] = max(c["size"], len(e.get("items") or []))
                c["pages"] += 1
                c["next"] = None if e.get("stop") else e.get("next")
                c["end"] = {"reason": e.get("stop") or "no_next", "last_url": e["url"], "next_url": e.get("next")}

        def ending(found, fresh, nxt) -> str | None:
            if found is None:
                return "error"
            return "empty" if not found else "repeat" if not fresh else None if nxt else "no_next"

        for entry in disc.get("entry_points") or []:
            c = chains.get(entry) or {"visited": set(), "seen": set(), "size": 0, "pages": 0, "next": entry}
            url, pair = c["next"], []
            while url and url not in c["visited"] and not full() and not pages_done():
                c["visited"].add(url)
                for attempt in (1, 2):
                    res = await get(url, **kw)
                    # a 404 is a page that does not exist (often the one after the last): an end, not an error
                    found = list(dict.fromkeys(_xpath_values(res.html, disc["item_selector"], res.final_url or url))) \
                        if res.ok and res.html else [] if res.status == "not_found" else None
                    nxt = _xpath_values(res.html, disc["next_selector"], res.final_url or url) \
                        if res.ok and res.html and disc.get("next_selector") else []
                    fresh = [u for u in found or [] if u not in c["seen"]]
                    reason = ending(found, fresh, nxt)
                    # a normal last page is short: a full one without a next link is worth a second look too
                    second_look = reason in ("error", "empty", "repeat") or (
                        reason == "no_next" and c["size"] and len(found) >= c["size"])
                    if not second_look or attempt == 2 or pages_done():
                        break
                c["pages"] += 1
                if found is None:
                    # not logged: a resumed discovery tries this page again
                    c["end"] = {"reason": "error", "last_url": url, "next_url": None}
                    break
                if len(pair) < 2:
                    pair.append(found)
                for u in found:
                    add({"url": u})
                c["seen"].update(found)
                c["size"] = max(c["size"], len(found))
                entry_log = {"kind": "listing", "entry": entry, "url": url, "next": nxt[0] if nxt else None,
                             "items": found}
                if reason in ("empty", "repeat"):  # the end, or a page repeated past the last one
                    entry_log["stop"] = reason
                    if found and nxt:
                        entry_log["loop"] = {"entry": entry, "url": url, "page": len(c["visited"]), "next": nxt[0]}
                        stats["loops"].append(entry_log["loop"])
                logged(entry_log)
                c["end"] = {"reason": reason or "limit", "last_url": url, "next_url": entry_log["next"]}
                url = None if entry_log.get("stop") else entry_log["next"]
            keep_pages(pair)
            if url and url in c["visited"] and (c.get("end") or {}).get("reason") == "limit":
                c["end"]["reason"] = "repeat"  # the next link leads back to a page this chain read
            if c.get("end"):
                stats["chains"].append({"entry": entry, "pages": c["pages"], **c["end"]})
    elif strategy == "target_search":
        if problem := (await client.check_endpoint(disc["endpoint"])  # free: refused before any spend
                       or await client.check_params(disc["endpoint"], disc.get("params"))):
            raise CrawlError(problem)
        pages = int(disc.get("pages") or 1)
        fetched = {(e.get("query"), e.get("page")): e.get("found") for e in log if e.get("kind") == "search"}
        for q in disc.get("queries") or []:
            pair = []
            for p in range(1, pages + 1):
                if (q, p) in fetched:  # resumed: this page was read; an empty one ended the query
                    if not fetched[(q, p)]:
                        break
                    continue
                if full() or pages_done():
                    break
                res = await get(q, endpoint=disc["endpoint"], geo_location=spec.fetch.geo_location,
                                extra={**(disc.get("params") or {}), "start_page": p})
                found = _organic_ids(res.parsed) if res.ok else []
                if len(pair) < 2 and found:
                    pair.append(found)
                for ident in found:
                    add({"url": ident})
                if res.ok:
                    logged({"kind": "search", "query": q, "page": p, "found": len(found)})
                if not found:
                    break
            keep_pages(pair)
    else:
        raise CrawlError(f"unknown declarative discovery strategy {strategy!r}")
    return list(items.values())


# ---------------------------------------------------------------------------- discovery completeness
# A listing that stops early (a transient bad page ends a chain, a pager capped at N pages) looks exactly like one
# that finished: no failed request, a final manifest. These checks compare what discovery found with what the site
# says it has, with why each chain ended, and with sibling sources; each finding is a warning for the user.

COVERAGE_MIN = 0.95  # discovered (+ dropped) below this share of the site's own total
SIBLING_MIN = 0.75  # a source below this share of its siblings' median (3+ sources of one site)
PAGER_CAP_PAGES = 10  # chains that all end without a next link at this page count or more: a capped pager?
_NUMBER = re.compile(r"\d{1,3}(?:[.,'   ]\d{3})+(?!\d)|\d+")


def read_chains(out_dir: Path) -> list[dict]:
    """Why each listing chain of a code crawler ended (storage.chain_end lines in chains.jsonl): the last line per
    chain entry, since a restarted crawl logs its chains again."""
    chains: dict[str, dict] = {}
    for line in _read_log(Path(out_dir) / "chains.jsonl"):
        if isinstance(line.get("entry"), str):
            chains[line["entry"]] = line
    return list(chains.values())


def read_dropped(out_dir: Path) -> int:
    """URLs a code crawler saw and deliberately left out (storage.drop)."""
    return len({d["url"] for d in _read_log(Path(out_dir) / "dropped.jsonl") if isinstance(d.get("url"), str)})


def count_in(text: str | None) -> int | None:
    """The item count in a page snippet: the largest number, thousands separators included ('Outdoor Schuhe
    (6,669)', '6.669 Artikel', '1-72 of 6 669 results')."""
    nums = [int(re.sub(r"\D", "", m)) for m in _NUMBER.findall(text or "")]
    return max(nums) if nums else None


async def _locator_text(html_text: str, selector: str) -> str | None:
    from dsb import html as H, regex_guard

    if selector.startswith("re:"):
        found = (await regex_guard.spans(selector[3:], [html_text or ""], 1))[0]
        if not found:
            return None
        start, end = found[0][1]
        return html_text[start:end] if start >= 0 else None
    hits = H.probe(html_text or "", selector, limit=1)
    return hits[0]["text"] if hits else None


async def expected_total(spec, plan: dict, client) -> dict | None:
    """The site's own item total from the plan's `expected_total` locators ({url, selector, note}: where the site
    shows its count; the plan holds no numbers): one request per locator, counts summed (one per category). None
    when the plan has no locator."""
    locs = [x for x in plan.get("expected_total") or [] if isinstance(x, dict) and x.get("url") and x.get("selector")]
    if not locs:
        return None
    parts = []
    for loc in locs:
        part = {"url": loc["url"], "selector": loc["selector"], "count": None}
        try:
            res = await client.fetch(loc["url"], **_profile_kwargs(spec))
            text = await _locator_text(res.html, loc["selector"]) if res.ok else None
            part.update(count=count_in(text), text=(text or "")[:120] or None,
                        error=None if res.ok else (res.error or res.status))
        except (ValueError, re.error) as e:
            part["error"] = f"bad selector: {e}"
        parts.append(part)
    counts = [p["count"] for p in parts]
    return {"count": sum(counts) if all(c is not None for c in counts) else None, "parts": parts}


def chain_summary(chains: list[dict]) -> dict:
    """Chains per end reason, and the chains worth a look (an error end, a stop before the pager's last page)."""
    by: dict[str, int] = {}
    for c in chains:
        by[c.get("reason") or "?"] = by.get(c.get("reason") or "?", 0) + 1
    odd = [c for c in chains if c.get("reason") == "error"
           or (c.get("pager_last") and c.get("reason") != "limit" and (c.get("pages") or 0) < c["pager_last"])]
    return {"total": len(chains), "by_reason": by, "flagged": odd[:10]}


def assess(found: int, chains: list[dict], *, expected: int | None = None, expected_from: str | None = None,
           dropped: int = 0, capped: bool = False, min_share: float = COVERAGE_MIN) -> list[dict]:
    """Signs that a discovery which ended normally stopped early: [{check, detail, ...}], all warnings.
    capped: a URL or page limit ended it, so the site's total is no yardstick."""
    flags = []
    if expected and not capped and found + dropped < min_share * expected:
        seen = f"{found:,} URLs" + (f" + {dropped:,} dropped" if dropped else "")
        flags.append({"check": "below_expected_total", "found": found, "dropped": dropped, "expected": expected,
                      "coverage": round((found + dropped) / expected, 3),
                      "detail": f"discovery found {seen}, {round(100 * (found + dropped) / expected)}% of the "
                                f"{expected:,} the site shows ({expected_from or 'expected'})"})
    errors = [c for c in chains if c.get("reason") == "error"]
    if errors:
        flags.append({"check": "chain_error", "chains": errors[:5], "count": len(errors),
                      "detail": f"{len(errors)} listing chain(s) ended on a page that failed twice, e.g. "
                                f"{errors[0].get('last_url') or errors[0].get('entry')} (page {errors[0].get('pages')})"})
    short = [c for c in chains if c.get("pager_last") and c.get("reason") not in ("limit", "error")
             and (c.get("pages") or 0) < c["pager_last"]]
    if short:
        c = short[0]
        flags.append({"check": "chain_short_of_pager", "chains": short[:5], "count": len(short),
                      "detail": f"{len(short)} listing chain(s) ended before the last page their pager shows, e.g. "
                                f"{c['entry']} at page {c.get('pages')} of {c['pager_last']} ({c.get('reason')})"})
    ends: dict[int, list] = {}
    for c in chains:
        if c.get("reason") == "no_next" and (c.get("pages") or 0) >= PAGER_CAP_PAGES:
            ends.setdefault(c["pages"], []).append(c["entry"])
    for pages, entries in ends.items():
        if len(entries) >= 2:
            flags.append({"check": "pager_cap", "pages": pages, "entries": entries[:5],
                          "detail": f"{len(entries)} listings end at exactly page {pages} without a next link: the "
                                    "site may cap its pager there; split the listing by filters (brand, "
                                    "subcategory, price) to reach every item"})
    return flags


def site_family(domains: list, fallback_url: str | None = None) -> str | None:
    """The site name shared by storefronts of one shop (bergfreunde.de, bergfreunde.ch -> bergfreunde)."""
    host = (domains[0] if domains else urlparse(fallback_url or "").hostname) or ""
    labels = [x for x in host.lower().split(".") if x and x != "www"]
    if len(labels) >= 3 and len(labels[-2]) <= 3 and len(labels[-1]) == 2:  # shop.co.uk
        labels = labels[:-1]
    return labels[-2] if len(labels) >= 2 else (labels[0] if labels else None)


def sibling_outliers(found: dict[str, tuple[str | None, int]]) -> dict[str, dict]:
    """{source: (family, discovered)} -> {source: flag} for sources far below the median of 3+ sources of the same
    site: storefronts of one shop usually list similar numbers of items."""
    groups: dict[str, list[str]] = {}
    for src, (fam, _) in found.items():
        if fam:
            groups.setdefault(fam, []).append(src)
    out = {}
    for fam, srcs in groups.items():
        if len(srcs) < 3:
            continue
        counts = sorted(found[s][1] for s in srcs)
        median = counts[len(counts) // 2] if len(counts) % 2 else (counts[len(counts) // 2 - 1] + counts[len(counts) // 2]) / 2
        for s in srcs:
            if median and found[s][1] < SIBLING_MIN * median:
                out[s] = {"check": "below_siblings", "found": found[s][1], "median": round(median),
                          "siblings": sorted(x for x in srcs if x != s),
                          "detail": f"discovery found {found[s][1]:,} URLs, {round(100 * found[s][1] / median)}% of "
                                    f"the median ({round(median):,}) of the {len(srcs)} {fam} sources"}
    return out
