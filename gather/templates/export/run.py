"""Standalone dataset runner: discover -> fetch -> parse -> JSONL, per source.

Layout (next to this file):
  sources/<source>/source.json      {"kind": "site" | "target" | "serp", "fetch": {render, geo_location,
                                      user_agent_type}, "discovery", "extract"}
  site sources:   sources/<source>/crawler/main.py (+ scraper.py, storage.py, ...) and parser/parser.py
                  with parse(html, url); without a crawler, discovery is declarative (sitemap, listing, url_list)
                  and crawler/scraper.py only fetches
  target / serp:  sources/<source>/map.py with map(parsed, url); pages come from an Oxylabs Web API dedicated
                  scraper (/v1/scrape/<endpoint>, parsed JSON); discovery is a URL/query list (url_list) or a
                  Web API search (target_search)

Credentials come from the environment only: OXYLABS_WEB_API_KEY (Oxylabs Web API key).
Output: output/<source>.jsonl (records), output/<source>.errors.jsonl (failures with a stage).
Re-running resumes: items already in output/<source>.jsonl are skipped.
--storage-type s3 / kafka also ships each source's records (env-configured, see README).
"""
import argparse
import asyncio
import importlib.util
import inspect
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent
FETCH_KEYS = ("render", "geo_location", "user_agent_type")
DEFAULT_STORAGE = "local"  # set at export time
DECLARATIVE = ("sitemap", "listing", "url_list", "target_search")
BASE_URL = "https://webapi.oxylabs.io"
ATTRIBUTION_HEADERS = ("User-Agent", "X-Oxylabs-Client")  # Gather usage metrics
CLIENT_TAG = "oxylabs-dataset-builder (export)"
RETRY_HTTP = (408, 429, 500, 502, 503, 504)
POLL_S = 5


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_config(src_dir: Path) -> dict:
    path = src_dir / "source.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"kind": "site"}


def fetch_params(fetch: dict) -> dict | None:
    params = {k: fetch[k] for k in FETCH_KEYS if fetch.get(k) not in (None, "", [], "auto")}
    return params or None


def runnable(src_dir: Path) -> bool:
    cfg = load_config(src_dir)
    strategy = (cfg.get("discovery") or {}).get("strategy")
    if cfg.get("kind", "site") == "site":
        return (src_dir / "parser" / "parser.py").exists() and (
            (src_dir / "crawler" / "main.py").exists() or strategy in DECLARATIVE)
    return (src_dir / "map.py").exists() and strategy in ("url_list", "target_search")


def item_key(url: str, params) -> str:
    return url if not params else url + " " + json.dumps(params, sort_keys=True)


# ---------------------------------------------------------------------------- site sources: crawler subprocess


def crawl(src_dir: Path, out_dir: Path, max_pages: int | None, max_urls: int | None) -> int:
    cmd = [sys.executable, "main.py", "--storage-type", "local"]
    if max_pages:
        cmd += ["--max-pages", str(max_pages)]
    if max_urls:
        cmd += ["--max-urls", str(max_urls)]
    env = {**os.environ, "OUTPUT_DIR": str(out_dir)}
    if max_urls:
        env["URL_LIMIT"] = str(max_urls)
    return subprocess.call(cmd, cwd=src_dir / "crawler", env=env)


def discovered_items(crawl_dir: Path) -> list[dict]:
    jsonl = crawl_dir / "discovered.jsonl"
    if jsonl.exists():
        items = {}
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                items.setdefault(item_key(d["url"], d.get("params")), d)
            except (ValueError, KeyError, TypeError):
                continue
        return list(items.values())
    legacy = crawl_dir / "discovered_urls.json"
    return [{"url": u} for u in json.loads(legacy.read_text(encoding="utf-8"))] if legacy.exists() else []


# ---------------------------------------------------------------------------- target / serp sources: parsed JSON


def _json(resp):
    try:
        return resp.json()
    except ValueError:
        return None


def _state(data):
    # sync answers carry "state", async jobs "status"
    return (data.get("state") or data.get("status")) if isinstance(data, dict) else None


async def target_parsed(client, query: str, endpoint: str, fetch: dict, extra: dict | None, retries: int = 3,
                        timeout: float = 180):
    """One Web API dedicated-scraper request (parsed JSON). Returns (parsed, status_code, error).
    A query posts to /v1/scrape/<endpoint>; a URL to /v1/scrape/<target>, which picks its parser from the URL."""
    if int((extra or {}).get("pages") or 1) > 1:  # N pages billed, one kept: refused like the engine does
        return None, None, "pages > 1 is not supported; request each page with start_page"
    web = query.startswith(("http://", "https://"))
    payload = {"url" if web else "query": query, "output": ["json"], "run_js": False}
    if fetch.get("geo_location"):
        payload["location"] = fetch["geo_location"]  # amazon*: a postal code; other targets: ISO-2
    if fetch.get("user_agent_type"):
        payload["device"] = fetch["user_agent_type"]
    payload.update(extra or {})
    base = os.environ.get("OXYLABS_BASE_URL", BASE_URL).rstrip("/")
    path = "/v1/scrape/" + (endpoint.split("/")[0] if web else endpoint)
    headers = {"Authorization": f"Bearer {os.environ['OXYLABS_WEB_API_KEY']}",
               **{h: os.environ.get("DSB_USER_AGENT") or CLIENT_TAG for h in ATTRIBUTION_HEADERS}}
    error, code = "no attempts", None
    for attempt in range(retries):
        if attempt:
            await asyncio.sleep(min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5))
        deadline = time.monotonic() + timeout
        try:
            resp = await client.post(base + path, json=payload, headers=headers, timeout=timeout)
        except Exception as e:  # transport errors and timeouts are retried
            error = f"{type(e).__name__}: {e}"
            continue
        data, expired = _json(resp), False
        while resp.status_code == 202 or _state(data) == "pending":  # an async job: poll it until done
            job = (data.get("metadata") or {}).get("request_id") if isinstance(data, dict) else None
            if not job:
                return None, None, "Web API answered pending without a request_id"
            left = deadline - time.monotonic()
            if left <= 0:
                return None, None, f"Web API job still pending after {timeout:g} s"
            await asyncio.sleep(min(POLL_S, left))
            try:
                polled = await client.get(f"{base}/v1/async/scrape/{job}", headers=headers, timeout=max(left, 1))
            except Exception:  # the job keeps running: poll again rather than pay for a resubmit
                continue
            if polled.status_code == 404:  # the job expired: submit it again
                expired = True
                break
            if polled.status_code in RETRY_HTTP and _state(_json(polled)) != "faulted":
                continue
            resp, data = polled, _json(polled)
        if expired:
            error = "Web API async job expired"
            continue
        title = str(data.get("title") or "") if isinstance(data, dict) else ""
        if resp.status_code == 429 and "QUOTA" in title.upper():
            return None, 429, f"Web API HTTP 429 {title}: the account's credit is used up"
        if resp.status_code in RETRY_HTTP or _state(data) == "faulted":
            error, code = f"Web API HTTP {resp.status_code} {title}".rstrip(), resp.status_code
            continue
        if resp.status_code != 200 or not isinstance(data, dict):
            hint = f"; {path} does not exist: {endpoint} takes an ID or keyword, not a URL" \
                if resp.status_code == 404 and web else ""
            return None, resp.status_code, f"Web API HTTP {resp.status_code} {title}: {resp.text[:200]}{hint}"
        result = (data.get("results") or [{}])[0]
        code = (((result.get("metadata") or {}).get("statuses") or {}).get("http_request") or {}).get("code")
        if code is not None and not 200 <= code < 300:
            return None, code, f"target status {code}"
        if not isinstance(result.get("json"), (dict, list)):
            return None, code, "no parsed content"
        return result["json"], code, None
    return None, code, error


def organic_ids(parsed) -> list[str]:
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


def xpath_values(html_text: str, xpath: str, base: str) -> list[str]:
    from lxml import html as lxml_html

    try:
        tree = lxml_html.fromstring(html_text)
    except Exception:  # an unparsable page yields nothing; the caller reports the empty result
        return []
    out = []
    for v in tree.xpath(xpath):
        if hasattr(v, "get"):
            v = v.get("href") or v.get("data-href") or v.text_content()
        v = str(v).strip()
        if v:
            out.append(urljoin(base, v))
    return out


def sitemap_locs(text: str) -> tuple[list[str], bool]:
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


async def declarative_items(src_dir: Path, cfg: dict, max_urls: int | None, max_pages: int | None = None) -> list[dict]:
    disc = cfg.get("discovery") or {}
    items: dict[str, dict] = {}
    fetched = 0

    def full() -> bool:
        return bool(max_urls) and len(items) >= max_urls

    def add(item):
        if not full():
            items.setdefault(item_key(item["url"], item.get("params")), item)

    async def page(scraper, url: str, params: dict | None) -> str | None:
        nonlocal fetched
        fetched += 1
        resp = await scraper.fetch_page(url, params)
        if resp.status == scraper.PageStatus.OK and resp.html_content:
            return resp.html_content
        print(json.dumps({"url": url, "message": f"discovery fetch failed: {resp.status}: "
                                                 f"{resp.error or resp.status_code}"}), flush=True)
        return None

    pages = int(disc.get("pages") or 1)
    if disc.get("strategy") == "url_list":
        if disc.get("file") and (src_dir / disc["file"]).exists():
            for ln in (src_dir / disc["file"]).read_text(encoding="utf-8").splitlines():
                if ln.strip() and not ln.lstrip().startswith("#"):
                    add({"url": ln.strip()})
        for u in disc.get("urls") or []:
            add({"url": u})
        for q in disc.get("queries") or []:
            for p in range(1, pages + 1):
                add({"url": q, "params": {"start_page": p}} if pages > 1 else {"url": q})
    elif disc.get("strategy") in ("sitemap", "listing"):
        scraper = load_module(f"scraper_{src_dir.name}", src_dir / "crawler" / "scraper.py")
        params = fetch_params(cfg.get("fetch") or {})
        if disc["strategy"] == "sitemap":
            plain = {k: v for k, v in (params or {}).items() if k != "render"}
            rx = re.compile(disc["url_pattern"]) if disc.get("url_pattern") else None
            queue, seen = list(disc.get("sitemaps") or []), set()
            seeds = set(queue)
            pattern = disc.get("sitemap_pattern")
            child_rx = re.compile(re.escape(pattern).replace(r"\{n\}", "[0-9]+")) if pattern else None
            while queue and not full() and not (max_pages and fetched >= max_pages):
                sitemap = queue.pop(0)
                if sitemap in seen:
                    continue
                seen.add(sitemap)
                text = await page(scraper, sitemap, plain or None)  # sitemaps are XML: never rendered
                locs, is_index = sitemap_locs(text) if text else ([], False)
                if is_index:
                    if child_rx and sitemap in seeds:
                        locs = [u for u in locs if child_rx.fullmatch(u)]
                        if not locs:
                            print(json.dumps({"url": sitemap, "message": "no children match sitemap_pattern"}), flush=True)
                    queue.extend(u for u in locs if u not in seen)
                    continue
                for u in locs:
                    if rx is None or rx.search(u):
                        add({"url": u})
        else:
            for entry in disc.get("entry_points") or []:
                url, visited = entry, set()
                while url and url not in visited and not full() and not (max_pages and fetched >= max_pages):
                    visited.add(url)
                    text = await page(scraper, url, params)
                    if not text:
                        break
                    for u in xpath_values(text, disc["item_selector"], url):
                        add({"url": u})
                    nxt = xpath_values(text, disc["next_selector"], url) if disc.get("next_selector") else []
                    url = nxt[0] if nxt else None
    elif disc.get("strategy") == "target_search":
        import httpx

        async with httpx.AsyncClient() as client:
            for q in disc.get("queries") or []:
                for p in range(1, pages + 1):
                    parsed, _, error = await target_parsed(client, q, disc["endpoint"], cfg.get("fetch") or {},
                                                           {**(disc.get("params") or {}), "start_page": p})
                    found = organic_ids(parsed) if parsed is not None else []
                    if error:
                        print(json.dumps({"query": q, "page": p, "message": f"search failed: {error}"}), flush=True)
                    if not found:
                        break
                    for ident in found:
                        add({"url": ident})
    return list(items.values())


# ---------------------------------------------------------------------------- fetch + parse


def to_records(result) -> list[dict]:
    """A parser may return one object or a list of them (listing pages)."""
    if result is None:
        return []
    if isinstance(result, list):
        return [r if isinstance(r, dict) else {"value": r} for r in result]
    return [result if isinstance(result, dict) else {"value": result}]


async def process(name: str, src_dir: Path, items: list[dict], out_dir: Path, concurrency: int) -> dict:
    cfg = load_config(src_dir)
    fetch = cfg.get("fetch") or {}
    site = cfg.get("kind", "site") == "site"
    if site:
        params = fetch_params(fetch)
        scraper = load_module(f"scraper_{name}", src_dir / "crawler" / "scraper.py")
        transform = load_module(f"parser_{name}", src_dir / "parser" / "parser.py").parse
    else:
        import httpx

        extract = cfg.get("extract") or {}
        client = httpx.AsyncClient()
        transform = load_module(f"map_{name}", src_dir / "map.py").map
    takes_url = len(inspect.signature(transform).parameters) >= 2

    records_path = out_dir / f"{name}.jsonl"
    errors_path = out_dir / f"{name}.errors.jsonl"
    done = set()
    if records_path.exists():
        for line in records_path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                done.add(item_key(d["_url"], d.get("_params")))
            except (ValueError, KeyError, TypeError):
                continue
    todo = [it for it in items if item_key(it["url"], it.get("params")) not in done]
    stats = {"ok": 0, "failed": 0, "records": 0, "offset": records_path.stat().st_size if records_path.exists() else 0}
    sem = asyncio.Semaphore(concurrency)

    with open(records_path, "a", encoding="utf-8") as records, open(errors_path, "a", encoding="utf-8") as errors:
        def fail(url, stage, error):
            stats["failed"] += 1
            errors.write(json.dumps({"_source": name, "_url": url, "stage": stage, "error": error}) + "\n")
            errors.flush()

        async def one(item):
            url = item["url"]
            async with sem:
                if site:
                    resp = await scraper.fetch_page(url, params)
                    ok = resp.status == scraper.PageStatus.OK and resp.html_content
                    payload, error = resp.html_content, f"{resp.status}: {resp.error or resp.status_code}"
                else:
                    payload, code, error = await target_parsed(client, url, extract["endpoint"], fetch,
                                                               {**(extract.get("params") or {}),
                                                                **(item.get("params") or {})})
                    ok = payload is not None
            now = datetime.now(timezone.utc).isoformat()
            if not ok:
                fail(url, "fetch", error)
                status = "fetch_failed"
            else:
                try:
                    rows = to_records(transform(payload, url) if takes_url else transform(payload))
                    if not rows:
                        fail(url, "parse", "parser returned nothing")
                        status = "empty"
                    else:
                        prov = {"_source": name, "_url": url, "_fetched_at": now}
                        if item.get("params"):
                            prov["_params"] = item["params"]
                        for row in rows:
                            records.write(json.dumps({**prov, **row}, ensure_ascii=False, default=str) + "\n")
                        records.flush()
                        stats["ok"] += 1
                        stats["records"] += len(rows)
                        status = "ok"
                except Exception as e:  # one bad page must not stop the run
                    fail(url, "parse", f"{type(e).__name__}: {e}")
                    status = "parse_error"
            print(json.dumps({"source": name, "urls_processed": stats["ok"] + stats["failed"],
                              "urls_total": len(todo), "url": url, "status": status}), flush=True)

        try:
            await asyncio.gather(*[one(it) for it in todo])
        finally:
            if not site:
                await client.aclose()
    return {"source": name, "skipped_done": len(items) - len(todo), **stats}


# ---------------------------------------------------------------------------- output sinks (local / s3 / kafka)


def save_results(name: str, records_path: Path, offset: int, storage_type: str) -> None:
    """Port of the app's parser storage: output/<source>.jsonl is always written; s3 uploads the whole file,
    kafka publishes the records not published yet. boto3 / confluent-kafka are imported only here."""
    if storage_type == "s3":
        _save_to_s3(name, records_path)
    elif storage_type == "kafka":
        # The watermark advances only after a confirmed delivery, so a failed publish is retried by the next run
        # (that run skips the done URLs and would otherwise publish nothing). The first run starts at `offset`.
        mark = records_path.with_name(f"{name}.kafka.offset")
        if not mark.exists():
            mark.write_text(str(offset), encoding="utf-8")
        start = int(mark.read_text(encoding="utf-8"))
        with open(records_path, "rb") as f:
            f.seek(start)
            data = f.read()
        _save_to_kafka(name, [line for line in data.splitlines() if line.strip()])
        mark.write_text(str(start + len(data)), encoding="utf-8")


def _save_to_s3(name: str, records_path: Path) -> None:
    import boto3

    bucket = os.environ.get("S3_BUCKET")
    if not bucket:
        raise ValueError("S3_BUCKET environment variable required")
    client_kwargs = {}
    if os.environ.get("AWS_DEFAULT_REGION"):
        client_kwargs["region_name"] = os.environ["AWS_DEFAULT_REGION"]
    if os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
        client_kwargs["aws_access_key_id"] = os.environ["AWS_ACCESS_KEY_ID"]
        client_kwargs["aws_secret_access_key"] = os.environ["AWS_SECRET_ACCESS_KEY"]
    key = os.environ.get("S3_KEY", "{source}.jsonl").format(source=name)
    boto3.client("s3", **client_kwargs).put_object(Bucket=bucket, Key=key, Body=records_path.read_bytes(),
                                                   ContentType="application/x-ndjson")
    print(json.dumps({"source": name, "message": f"uploaded to s3://{bucket}/{key}"}), flush=True)


def _save_to_kafka(name: str, lines: list[bytes]) -> None:
    from confluent_kafka import Producer

    topic = os.environ.get("KAFKA_TOPIC", "parsed-results")
    protocol = os.environ.get("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT")
    conf = {"bootstrap.servers": os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
            "security.protocol": protocol}
    if protocol in ("SASL_PLAINTEXT", "SASL_SSL"):
        conf["sasl.mechanism"] = os.environ.get("KAFKA_SASL_MECHANISM", "PLAIN")
        conf["sasl.username"] = os.environ.get("KAFKA_SASL_USERNAME", "")
        conf["sasl.password"] = os.environ.get("KAFKA_SASL_PASSWORD", "")
    failed = []

    def delivered(err, msg):
        if err is not None:
            failed.append(str(err))

    producer = Producer(conf)
    for line in lines:
        while True:
            try:
                producer.produce(topic, value=line, on_delivery=delivered)
                break
            except BufferError:  # the local queue is full: serve callbacks until it drains
                producer.poll(1)
        producer.poll(0)
    undelivered = producer.flush(float(os.environ.get("KAFKA_FLUSH_TIMEOUT", "120"))) + len(failed)
    if undelivered:  # produce() is asynchronous: only the callbacks and flush() know what really arrived
        raise RuntimeError(f"{undelivered} of {len(lines)} records not delivered" + (f": {failed[0]}" if failed else ""))
    print(json.dumps({"source": name, "message": f"published {len(lines)} records to Kafka topic {topic}"}),
          flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the exported dataset pipeline")
    ap.add_argument("--source", action="append", help="Source to run (repeatable; default: all)")
    ap.add_argument("--max-pages", type=int, default=None, help="Crawler page limit")
    ap.add_argument("--max-urls", type=int, default=None, help="URL limit per source")
    ap.add_argument("--skip-crawl", action="store_true", help="Reuse URLs from a previous crawl")
    ap.add_argument("--output-dir", default="output")
    ap.add_argument("--concurrency", type=int, default=int(os.environ.get("MAX_CONCURRENCY", "8")))
    ap.add_argument("--storage-type", default=DEFAULT_STORAGE,
                    choices=["local", "s3", "kafka"], help="Where records go besides output/ (default %(default)s)")
    args = ap.parse_args()

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    if not os.environ.get("OXYLABS_WEB_API_KEY"):
        print("Set OXYLABS_WEB_API_KEY (an Oxylabs Web API key).", file=sys.stderr)
        return 2
    os.environ.setdefault("DSB_USER_AGENT", CLIENT_TAG)

    sources_dir = ROOT / "sources"
    names = args.source or sorted(p.name for p in sources_dir.iterdir() if runnable(p))
    if skipped := [n for n in names if not runnable(sources_dir / n)]:
        print(f"Cannot run: {', '.join(skipped)} (see the README sources table).", file=sys.stderr)
        return 2
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    summary, sink_failed = [], False
    for name in names:
        src_dir = sources_dir / name
        crawl_dir = out_dir / name
        cfg = load_config(src_dir)
        if cfg.get("kind", "site") == "site" and (src_dir / "crawler" / "main.py").exists():
            if not args.skip_crawl:
                code = crawl(src_dir, crawl_dir, args.max_pages, args.max_urls)
                if code != 0:
                    print(json.dumps({"source": name, "message": f"crawler exited with {code}"}), flush=True)
            items = discovered_items(crawl_dir)
        elif args.skip_crawl and (crawl_dir / "discovered.jsonl").exists():
            items = discovered_items(crawl_dir)
        else:
            items = asyncio.run(declarative_items(src_dir, cfg, args.max_urls, args.max_pages))
            crawl_dir.mkdir(parents=True, exist_ok=True)
            (crawl_dir / "discovered.jsonl").write_text("".join(json.dumps(it) + "\n" for it in items),
                                                        encoding="utf-8")
        if args.max_urls:
            items = items[:args.max_urls]
        if not items:
            print(json.dumps({"source": name, "message": "no URLs discovered"}), flush=True)
            continue
        result = asyncio.run(process(name, src_dir, items, out_dir, args.concurrency))
        try:
            save_results(name, out_dir / f"{name}.jsonl", result.pop("offset"), args.storage_type)
        except Exception as e:  # records stay in output/; report the sink failure and exit non-zero
            sink_failed = True
            print(json.dumps({"source": name, "message": f"{args.storage_type} storage failed: "
                                                         f"{type(e).__name__}: {e}"}), flush=True)
        summary.append(result)
    print(json.dumps({"message": "done", "summary": summary}), flush=True)
    return 1 if sink_failed or not summary else 0


if __name__ == "__main__":
    sys.exit(main())
