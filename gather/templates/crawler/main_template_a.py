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
