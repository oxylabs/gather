# Code templates

The canonical files live in `${CLAUDE_PLUGIN_ROOT}/templates/crawler/`. Copy them; the code blocks below are verbatim copies kept for reading (a test keeps them in sync). Adapt the crawling logic to the plan, but keep the structure.

## scraper.py, storage.py, requirements.txt

Never write `scraper.py` or `storage.py`: `mcp__plugin_gather_lab__validate` with `kind: "crawler"` copies the canonical versions into `crawler/`. Copy `${CLAUDE_PLUGIN_ROOT}/templates/crawler/requirements.txt` unchanged. Read the canonical `scraper.py` and `storage.py` in that folder when you need their exact behaviour.

Usage in your code (async); this is how all page fetching must look:

```python
from scraper import PageStatus, fetch_page

response = await fetch_page(url, params=FETCH_PARAMS)
if response.status == PageStatus.OK:
    html = response.html_content
```

`response.status` is `OK` only for a 2xx target page with content; a 404 is `NOT_FOUND`, other target errors are `FAILED`. `response.status_code` and `response.error` say why.

`FETCH_PARAMS` takes only `render` (`True` for JS pages), `geo_location` (ISO-2; by default the URL's country TLD) and `user_agent_type` (`desktop` or `mobile`):

```python
FETCH_PARAMS = {"render": True, "geo_location": "DE"}
```

The Oxylabs Web API has no XHR capture, browser instructions, or custom headers and cookies. Any other key makes `fetch_page` fail with no request sent. Never substitute a browser for a page that needs scrolling, clicks or cookies: report it back instead.

## main.py: choose the template that matches the strategy

- **Template A, HTML crawling:** server-rendered sites, or JS sites where the probe chose `use_run_js`.
- **Template B, API crawling:** JS sites where the probe chose `use_api`; call the endpoint directly (plain GET only).

Both keep argparse with `--max-pages`, `--max-urls` and `--storage-type` (do not remove them; there is no `--test` flag), stream every URL through `emit()`, and use `gather()` or a worker pool (never sequential loops, never barrier batches).

### Template A: HTML crawling (`templates/crawler/main_template_a.py`)

```python
"""URL discovery crawler: Template A (HTML crawling).

Keep the structure: argparse with --max-pages/--max-urls/--storage-type, a semaphore
with one gather() for categories, a worker pool for pagination, every URL sent to
storage.emit() as soon as it is found, every listing chain ended with
storage.chain_end(), JSON progress lines on stdout.
"""
import argparse
import asyncio
import json
import os

from discovery_spider import extract_item_urls
from navigation import extract_navigation_links
from scraper import PageStatus, fetch_page
from storage import chain_end, emit, finalize

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # optional: the Gather engine injects OXYLABS_WEB_API_KEY itself
    pass

START_URL = "https://example.com"  # Replace with the actual start URL
# Fetch parameters from the explore plan: render (True for JS pages), geo_location, user_agent_type.
FETCH_PARAMS = None

# Crawling is I/O-bound. Do NOT hardcode a low value to throttle test runs:
# bound tests with --max-pages/--max-urls instead.
CONCURRENCY = int(os.getenv("CRAWLER_CONCURRENCY", "25"))


def log_progress(pages_fetched, max_pages, urls_found, message):
    """Print a JSON progress line for the test runner."""
    print(json.dumps({
        "pages_fetched": pages_fetched,
        "pages_total": max_pages,
        "urls_found": urls_found,
        "message": message,
    }), flush=True)


async def run_crawler(start_url: str, max_pages: int = None, max_urls: int = None):
    """Run the planned crawl and return the discovered item URLs."""
    sem = asyncio.Semaphore(CONCURRENCY)
    all_urls = set()
    pages_fetched = 0
    stop = False

    def collect(urls):
        nonlocal stop
        for u in urls:
            if stop or u in all_urls:
                continue
            if max_urls and len(all_urls) >= max_urls:
                stop = True
                return
            if not emit(u):
                stop = True
                return
            all_urls.add(u)

    def budget_spent():
        return stop or (max_pages and pages_fetched >= max_pages) or (max_urls and len(all_urls) >= max_urls)

    async def fetch_with_sem(url):
        async with sem:
            return url, await fetch_page(url, params=FETCH_PARAMS)

    def ending(data, chain):
        """Why this page ends its chain, or None when the chain goes on to data["next_page"]."""
        if data is None:
            return "error"
        if not data["items"]:
            return "empty"
        if all(u in chain["items"] for u in data["items"]):
            return "repeat"  # many sites repeat their last page under page N+1, N+2, ... and still link a next page
        return None if data.get("next_page") else "no_next"

    def suspicious(data, reason, chain):
        """An ending worth a second look: a page that failed, came back empty or repeated the chain, a full page
        without a next link, or a stop before the last page number the pager showed. A transient bad page would
        otherwise end the listing early and look exactly like its real end."""
        if reason != "no_next":
            return True
        pager_last = max(chain["pager_last"], data.get("last_page") or 0)
        return (chain["size"] and len(data["items"]) >= chain["size"]) or chain["pages"] + 1 < pager_last

    async def read_listing(url, chain, resp=None):
        """Read one listing page of a chain (fetching it again once when its ending is suspicious); returns the
        next page URL, or None after logging why the chain ended."""
        nonlocal pages_fetched
        for attempt in (1, 2):
            if resp is None:
                _, resp = await fetch_with_sem(url)
                pages_fetched += 1
            # a 404 is a page that does not exist (often the one after the last): an end, not an error
            data = extract_item_urls(resp.html_content, url) if resp.status == PageStatus.OK else \
                {"items": [], "next_page": None} if resp.status == PageStatus.NOT_FOUND else None
            reason = ending(data, chain)
            if reason is None or attempt == 2 or budget_spent() or not suspicious(data, reason, chain):
                break
            resp = None
        chain["pages"] += 1
        chain["last_url"] = url
        if data is not None:
            collect(data["items"])
            chain["items"].update(data["items"])
            chain["size"] = max(chain["size"], len(data["items"]))
            chain["pager_last"] = max(chain["pager_last"], data.get("last_page") or 0)
        nxt = data and data.get("next_page")
        if reason is None and nxt in seen_pages:
            reason = "repeat"  # another chain already reads that page
        if reason is None and budget_spent():
            reason = "limit"
        if reason:
            chain_end(chain["entry"], reason, chain["pages"], url, next_url=nxt or None,
                      pager_last=chain["pager_last"] or None)
            return None
        seen_pages.add(nxt)
        return nxt

    # --- STAGE 1: start page ---
    response = await fetch_page(start_url, params=FETCH_PARAMS)
    pages_fetched += 1
    if response.status != PageStatus.OK:
        log_progress(pages_fetched, max_pages, 0, f"Failed to fetch start page: {response.error}")
        return []
    categories = extract_navigation_links(response.html_content, start_url)
    log_progress(pages_fetched, max_pages, 0, f"Fetched start page, found {len(categories)} category links")
    if budget_spent():
        return list(all_urls)

    # --- STAGE 2: all category pages concurrently (one gather, semaphore-bounded) ---
    if max_pages:
        categories = categories[:max_pages - pages_fetched]
    results = await asyncio.gather(*[fetch_with_sem(u) for u in categories])
    pages_fetched += len(results)
    seen_pages = set(categories)
    chains = [{"entry": url, "items": set(), "pages": 0, "size": 0, "pager_last": 0, "last_url": None}
              for url, _ in results]
    nexts = await asyncio.gather(*[read_listing(url, chain, resp) for (url, resp), chain in zip(results, chains)])
    next_pages = [(nxt, chain) for nxt, chain in zip(nexts, chains) if nxt]
    log_progress(pages_fetched, max_pages, len(all_urls),
                 f"Fetched {len(results)} categories, found {len(all_urls)} URLs")

    # --- STAGE 3: pagination with a worker pool ---
    # The page list grows as we crawl, so it can't be one gather(). Long-lived workers
    # pull from a queue: no barrier, a slow page never blocks the others.
    # Each queued page carries its category's chain: the items it listed, so a page that
    # adds nothing new ends the category, and why it ended (storage.chain_end).
    queue = asyncio.Queue()
    for entry in next_pages:
        queue.put_nowait(entry)

    async def paginate_worker():
        while True:
            url, chain = await queue.get()
            try:
                if budget_spent():  # drain, budget spent
                    chain_end(chain["entry"], "limit", chain["pages"], chain["last_url"], next_url=url,
                              pager_last=chain["pager_last"] or None)
                    continue
                nxt = await read_listing(url, chain)
                if nxt:
                    queue.put_nowait((nxt, chain))
                if pages_fetched % 10 == 0:
                    log_progress(pages_fetched, max_pages, len(all_urls),
                                 f"Fetched {pages_fetched} pages, {queue.qsize()} queued, {len(all_urls)} URLs total")
            finally:
                queue.task_done()

    workers = [asyncio.create_task(paginate_worker()) for _ in range(CONCURRENCY)]
    await queue.join()
    for w in workers:
        w.cancel()
    await asyncio.gather(*workers, return_exceptions=True)

    log_progress(pages_fetched, max_pages, len(all_urls),
                 f"Pagination done: {pages_fetched} pages, {len(all_urls)} URLs total")
    return list(all_urls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="URL Discovery Crawler")
    parser.add_argument("--max-pages", type=int, default=None, help="Max pages to fetch (no limit if omitted)")
    parser.add_argument("--max-urls", type=int, default=None, help="Stop after collecting N URLs (no limit if omitted)")
    parser.add_argument("--storage-type", type=str, default="local", choices=["local", "s3", "kafka"],
                        help="Storage backend (default: local)")
    parser.add_argument("--start-url", type=str, default=None, help="Starting URL (uses START_URL if omitted)")
    args = parser.parse_args()

    asyncio.run(run_crawler(start_url=args.start_url or START_URL, max_pages=args.max_pages, max_urls=args.max_urls))
    urls = finalize(storage_type=args.storage_type)
    print(f"Discovered {len(urls)} URLs")
```

### Template B: API crawling (`templates/crawler/main_template_b.py`)

Replace the CONFIG block with what the probe found and document the endpoint and pagination scheme at the top of the file. When Template B applies, `navigation.py` and `discovery_spider.py` become thin: keep them as no-op modules (they return empty results) so the file set stays complete.

```python
"""URL discovery crawler: Template B (JSON API crawling, when the probe chose use_api).

Call the discovered endpoint directly: no rendering, no HTML parsing. Replace the
CONFIG block with what the probe found and document the endpoint here.
Plain GET endpoints only: the Web API sends no custom headers, cookies or POST bodies.
Keep: argparse with --max-pages/--max-urls/--storage-type, the worker pool,
storage.emit() for every URL, storage.chain_end() for the sweep, JSON progress lines.
"""
import argparse
import asyncio
import json
import os

from scraper import PageStatus, fetch_page
from storage import chain_end, emit, finalize

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # optional: the Gather engine injects OXYLABS_WEB_API_KEY itself
    pass

# --- CONFIG discovered by the API probe ---
# Endpoint:    https://example.com/api/items?page={n}&limit=50
# Response:    {"items": [{"id": ..., "url": ...}, ...], "has_next": true, "page": N}
# Item URL:    use item["url"] directly, or construct it from item["id"]: /product/{id}
API_URL_PATTERN = "https://example.com/api/items?page={page}&limit=50"
FIRST_PAGE = 1
ITEMS_KEY = "items"        # where the array lives in the response
URL_FIELD = "url"          # field on each item containing the target URL
HAS_NEXT_KEY = "has_next"  # pagination flag
FETCH_PARAMS = None        # e.g. {"geo_location": "DE"}
# ------------------------------------------

CONCURRENCY = int(os.getenv("CRAWLER_CONCURRENCY", "25"))


def log_progress(pages_fetched, max_pages, urls_found, message):
    print(json.dumps({
        "pages_fetched": pages_fetched, "pages_total": max_pages,
        "urls_found": urls_found, "message": message,
    }), flush=True)


def extract_urls(data: dict) -> list[str]:
    items = data.get(ITEMS_KEY, []) or []
    return [item[URL_FIELD] for item in items if isinstance(item, dict) and item.get(URL_FIELD)]


async def fetch_api_page(page: int):
    """(data, missing). missing is True only when the API says the page does not exist (404)."""
    resp = await fetch_page(API_URL_PATTERN.format(page=page), params=FETCH_PARAMS)
    if resp.status == PageStatus.NOT_FOUND:
        return None, True
    if resp.status != PageStatus.OK:
        return None, False
    try:
        return json.loads(resp.html_content), False
    except (TypeError, json.JSONDecodeError):
        return None, False


async def run_crawler(max_pages: int = None, max_urls: int = None):
    all_urls = set()
    pages_fetched = 0
    stop = False
    # Pages are sequential integers. Workers claim the next number until a page says
    # it is the last, so at most CONCURRENCY pages (each read twice) are fetched past the
    # end and there is no batch barrier. Only has_next=false, an empty page, a page whose URLs were all
    # seen already (APIs that repeat the last page with has_next=true) or a 404 ends the sweep.
    # A page that would end the sweep is fetched once more first (a transient empty or
    # error answer must not cut the listing short). A failed page is retried once
    # afterwards; CONCURRENCY failures in a row (the API is down) stop the sweep.
    next_page = FIRST_PAGE
    last_page, end_reason = None, None
    failed, lost = [], []
    streak = 0

    def collect(urls):
        nonlocal stop
        for u in urls:
            if stop or u in all_urls:
                continue
            if (max_urls and len(all_urls) >= max_urls) or not emit(u):
                stop = True
                return
            all_urls.add(u)

    def end_at(page, reason):
        nonlocal last_page, end_reason
        if last_page is None or page < last_page:
            last_page, end_reason = page, reason

    def ending(data, missing):
        """Why this page ends the sweep (storage.chain_end reasons), or None."""
        if missing:
            return "no_next"
        urls = extract_urls(data)
        if not urls:
            return "empty"
        if all(u in all_urls for u in urls):
            return "repeat"
        return None if data.get(HAS_NEXT_KEY, False) else "no_next"

    async def fetch_one(page):
        """Fetch one page, emit its URLs and advance pagination. False when the fetch failed."""
        nonlocal pages_fetched
        for attempt in (1, 2):
            data, missing = await fetch_api_page(page)
            pages_fetched += 1
            if data is None and not missing:
                log_progress(pages_fetched, max_pages, len(all_urls), f"Page {page} failed or was not JSON")
                return False
            reason = ending(data, missing)
            if reason is None or attempt == 2 or stop or (last_page is not None and page > last_page):
                break  # no second look past a known end
        if missing:
            end_at(page, reason)
            return True
        collect(extract_urls(data))
        if reason:
            end_at(page, reason)
        if pages_fetched % 10 == 0 or pages_fetched == 1:
            log_progress(pages_fetched, max_pages, len(all_urls),
                         f"Fetched {pages_fetched} pages, {len(all_urls)} URLs total")
        return True

    async def worker():
        nonlocal next_page, streak
        while True:
            if stop or streak >= CONCURRENCY or (max_pages and next_page - FIRST_PAGE >= max_pages) \
                    or (last_page is not None and next_page > last_page):
                return
            page = next_page
            next_page += 1
            if await fetch_one(page):
                streak = 0
            else:
                streak += 1
                failed.append(page)

    async def retry_worker():
        while failed and not stop:
            page = failed.pop(0)
            if (last_page is None or page <= last_page) and not await fetch_one(page):
                lost.append(page)

    # Probe the first page alone so a wrong endpoint costs one request, not CONCURRENCY.
    first, _ = await fetch_api_page(FIRST_PAGE)
    pages_fetched = 1
    if first is None:
        log_progress(pages_fetched, max_pages, 0, "API probe failed")
        return []
    collect(extract_urls(first))
    next_page = FIRST_PAGE + 1
    if not extract_urls(first) or not first.get(HAS_NEXT_KEY, False):
        last_page, end_reason = FIRST_PAGE, "empty" if not extract_urls(first) else "no_next"
    log_progress(pages_fetched, max_pages, len(all_urls), f"Page {FIRST_PAGE}: {len(all_urls)} URLs")

    await asyncio.gather(*[worker() for _ in range(CONCURRENCY)])
    await asyncio.gather(*[retry_worker() for _ in range(CONCURRENCY)])
    notes = ""
    if streak >= CONCURRENCY:
        notes += f"; stopped after {streak} failed pages in a row"
    if lost:
        notes += f"; pages that failed twice: {sorted(lost)}"
    reached = last_page if last_page is not None else next_page - 1
    reason = "error" if lost or streak >= CONCURRENCY else end_reason or "limit"
    chain_end(API_URL_PATTERN, reason, reached - FIRST_PAGE + 1, API_URL_PATTERN.format(page=reached))
    log_progress(pages_fetched, max_pages, len(all_urls),
                 f"Done: {pages_fetched} pages, {len(all_urls)} URLs total{notes}")
    return list(all_urls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="API-based URL Discovery Crawler")
    parser.add_argument("--max-pages", type=int, default=None)
    parser.add_argument("--max-urls", type=int, default=None)
    parser.add_argument("--storage-type", type=str, default="local", choices=["local", "s3", "kafka"])
    args = parser.parse_args()

    asyncio.run(run_crawler(max_pages=args.max_pages, max_urls=args.max_urls))
    urls = finalize(storage_type=args.storage_type)
    print(f"Discovered {len(urls)} URLs")
```

## navigation.py: signature (`templates/crawler/navigation.py`)

```python
from urllib.parse import urljoin

from bs4 import BeautifulSoup


def extract_navigation_links(html: str, base_url: str) -> list[str]:
    """Extract navigation/category links from a page.
    Returns a list of absolute URLs."""
    soup = BeautifulSoup(html, "html.parser")
    links = []
    # ... implement based on the plan's selectors, e.g.:
    # for a in soup.select("nav a[href]"):
    #     links.append(urljoin(base_url, a["href"]))
    return links
```

## discovery_spider.py: signature (`templates/crawler/discovery_spider.py`)

```python
from urllib.parse import urljoin

from bs4 import BeautifulSoup


def extract_item_urls(html: str, base_url: str) -> dict:
    """Extract item URLs and pagination from a listing page.
    Returns a dict with 'items' (list of absolute URLs), 'next_page' (URL or None) and
    'last_page' (the highest page number the pager shows, or None when it shows none:
    a chain that stops before it is read twice and flagged)."""
    soup = BeautifulSoup(html, "html.parser")
    results = {"items": [], "next_page": None, "last_page": None}
    # ... implement based on the plan's selectors, e.g.:
    # results["items"] = [urljoin(base_url, a["href"]) for a in soup.select("a.product-card[href]")]
    # nxt = soup.select_one("a[rel=next][href]")
    # results["next_page"] = urljoin(base_url, nxt["href"]) if nxt else None
    # nums = [int(a.get_text(strip=True)) for a in soup.select(".pagination a") if a.get_text(strip=True).isdigit()]
    # results["last_page"] = max(nums, default=None)
    return results
```

## Dockerfile

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENTRYPOINT ["python", "main.py"]
CMD []
```

`ENTRYPOINT` lets CLI arguments pass through:

```bash
docker run --env-file .env my-crawler                              # full crawl
docker run --env-file .env my-crawler --max-pages 5 --max-urls 100 # limited crawl
```

Also write a `.dockerignore` next to it containing `.env*`, `test_runs/`, `output/` and `__pycache__/`, so keys never get baked into an image.

## .env.example (never a real .env)

```
# Oxylabs Web API key (sent as Bearer token)
OXYLABS_WEB_API_KEY=your-oxylabs-web-api-key

# Standalone S3 (--storage-type s3). Do not invent AWS_BUCKET_NAME.
# S3_BUCKET=my-bucket
# S3_PREFIX=optional/prefix/for/chunked/sink/
# AWS_DEFAULT_REGION=eu-west-1
```
