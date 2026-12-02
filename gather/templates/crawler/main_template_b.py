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
