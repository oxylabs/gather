---
name: crawler-playbook
description: How to write and test a portable Python URL-discovery crawler for a Gather source - templates, Web API fetching with fetch_page, API replay, rendering, concurrency, storage sink, the JSON progress contract, chain-end logging and the 14-item completion gate. Load when generating or fixing crawler code.
user-invocable: false
---

# Crawler playbook

Write a self-contained, **portable** Python crawler that discovers and collects URLs, following the approved explore plan **exactly**. The plan (`explore/plan.json` and `explore/diagram.mmd`) is the strategy: follow it strictly. If a crawler already exists, refine it; don't restart.

## Non-negotiable rules

1. **URL discovery only.** In scope: navigating categories, pagination, collecting item URLs. Out of scope: extracting titles, prices or any item data.
2. **Files live in `datasets/<ds>/sources/<src>/crawler/`**, written with absolute paths: `main.py`, `scraper.py`, `storage.py`, `navigation.py`, `discovery_spider.py`, `requirements.txt`, `Dockerfile`. Dev tests write to `crawler/test_runs/`.
3. **Never write `scraper.py` or `storage.py`.** `mcp__plugin_gather_lab__validate` with `kind: "crawler"` copies the canonical versions from `${CLAUDE_PLUGIN_ROOT}/templates/crawler/` into `crawler/`, so edits would be lost anyway. Copy `requirements.txt` from the same folder unchanged.
4. **All fetching goes through `await fetch_page(url, params=FETCH_PARAMS)`** (the Oxylabs Web API). No browser (Playwright, a local Chrome or any other), no Selenium, raw httpx/aiohttp, `requests`, or imports from the Gather engine. No placeholder code ("live crawling not implemented yet"). No virtualenvs, no `pip install`.
5. **Default to plain HTML crawling.** Escalate only when the plan says `javascript_required: true`: an API that replays through the Web API first (Strategy 2), then rendering (Strategy 3). See the decision tree below.
6. **The fetch profile applies to every fetch.** Build `FETCH_PARAMS` once in `main.py` from `source.yaml` `fetch` (`render`, `geo_location`, `user_agent_type`; nothing else) and pass it to every call in `navigation.py` and `discovery_spider.py`. Never hardcode it per module. The Web API sends no custom headers, cookies or POST bodies: an API that needs them can't be used.
7. **Concurrency:** a semaphore plus **one `asyncio.gather()`** over a known list; a **worker pool** for pagination discovered page by page. Never sequential `for url in urls: await ...` loops. **Never slice a known list into barrier batches** (`for i in range(0, len(urls), n)`): each slice waits for its slowest request, a 3-5x slowdown. `CONCURRENCY = int(os.getenv("CRAWLER_CONCURRENCY", "25"))`: never hardcode a lower value to throttle tests.
8. **CLI contract:** `python main.py --max-pages N --max-urls M --storage-type local|s3|kafka`. The presence of `--max-pages`/`--max-urls` is test mode; there is no `--test` flag. Limits must break the loops.
9. **Every URL goes to the sink as it is found:** `storage.emit(url)`; stop when it returns False. At the end, `storage.finalize(storage_type=args.storage_type)` is the only output step. `main.py` never writes URL files itself.
10. **JSON progress lines** on stdout with `flush=True`: `{"pages_fetched":1,"pages_total":3,"urls_found":47,"message":"Fetched page 1"}`.
11. **Dockerfile uses `ENTRYPOINT ["python", "main.py"]`**, never `CMD`, so `docker run crawler --max-pages 5` passes arguments through.
12. **Test tiny, test real.** Every run during development is `net.crawl_test` with `max_pages` 1 and `max_urls` 10 (or similar); `net.exec` runs only the pagination and API discovery probes. Never run unlimited crawls; never run Docker builds. All sample URLs shown to the user come from real runs. Never fabricate output.
13. **Pagination is validated, not assumed:** `test_runs/pagination_validation_*.json` with the overlap verdict. `broken` (over 50% overlap) means the crawler must not ship. Test the **tail** too: the last page and the page after it (`${CLAUDE_SKILL_DIR}/TESTING.md`). Many sites repeat their last page under every higher number, or show page 1 again; the stop rule must end the chain there.
14. **Credentials:** never write keys anywhere. The engine injects `OXYLABS_WEB_API_KEY` into `mcp__plugin_gather_net__exec` and `crawl_test` subprocesses only.
15. **A listing that stops early must look different from one that finished.** A transient bad page (a 200 error shell, an empty page, a cached repeat) ends a chain just like its real end, and nothing fails. So, as both templates do:
    - before a page ends its chain (failed, empty, nothing new, or a full page without a next link), fetch it **once more**;
    - end every chain with `storage.chain_end(entry, reason, pages, last_url, next_url=..., pager_last=...)`: `no_next`, `repeat`, `empty`, `error` (failed twice) or `limit`. The run compares these with the site and flags chains that ended on an error or before the pager's last page;
    - have `extract_item_urls` return `last_page`, the highest page number the pager shows, when the site shows one;
    - send every URL the crawl sees and deliberately leaves out (accessories in a shoe category) to `storage.drop(url)`, so the run can compare kept + dropped with the site's own total (`plan.json` `expected_total`).
16. **A capped pager hides items.** Some sites stop pagination at a fixed page (50, 100) whatever the category size. When the plan says so, or several listings end at the same page number, partition the listing by filters from the plan (brand, subcategory, price range, sort order) so that no partition hits the cap, and let `emit()` deduplicate.

## Strategy decision tree

```
javascript_required = false  →  Strategy 1: plain HTML crawling (default)
javascript_required = true   →  Strategy 2 (replayed API), then 3 (render)
```

| Exploration signal | Strategy | Template | Requests |
|---|---|---|---|
| Server-rendered, static HTML | 1. Plain HTML crawling | A | few |
| JS required + a GET API that replays through the Web API | 2. API crawling | B | few |
| JS required + items in the rendered HTML or its embedded JSON | 3. Rendering | A with `FETCH_PARAMS = {"render": True}` | slower pages |

- **Strategy 1.** Fetch HTML, parse links with BeautifulSoup, follow pagination. No `render`, no API probing.
- **Strategy 2 (mandatory first step when JS is required).** Use the plan's `crawl_plan.discovered_apis` whose `replay` worked (the explore stage found the call in the page, and fetched it through the Web API). Save `test_runs/api_discovery_*.json` with the endpoint you chose and why (`${CLAUDE_SKILL_DIR}/TESTING.md` → API discovery decision) **before** writing crawl logic. With `use_api`, the crawler calls the endpoint directly (Template B, plain GET) and never renders listing pages. An API URL you find yourself must be replayed first: return it to the main conversation, which fetches it with `net.fetch(mode="single")`. Don't give up early: read a saved sample and compare several calls.
- **Strategy 3.** `FETCH_PARAMS = {"render": True}` (decision `use_run_js`), then parse the rendered HTML, or the page's embedded JSON (`__NEXT_DATA__`, `application/ld+json`, inline state) when the links live there.
- **Neither works** (the items appear only after clicks or scrolling, or the API needs cookies, headers or POST): stop and end with a `NEEDS_DECISION` block saying why the Web API can't reach the items: the main conversation decides.

When in doubt, test a plain fetch first: if the HTML already contains the item links, you're done.

A crawler never fetches or checks `robots.txt`: Gather does not follow its rules (fetch-policy rule 10). Sitemaps found while exploring are used like any other link source.

## Completion gate (checked in code by `mcp__plugin_gather_lab__validate` with `kind: "crawler"`)

1. FILES: all 7 files exist in `crawler/`.
2. ARGPARSE: `main.py` accepts `--max-pages`, `--max-urls` and `--storage-type`.
3. LIMITS: `main.py` respects `max_pages` and `max_urls` (breaks loops).
4. PROGRESS: JSON progress lines with `flush=True`.
5. VERIFY: `python main.py --max-pages 1 --max-urls 10 --storage-type local` runs without errors. "unrecognized arguments" means the implementation is wrong.
6. DOCKERFILE: `ENTRYPOINT ["python", "main.py"]`, not `CMD`.
7. TESTS: a successful crawl test found real URLs (or, from older crawlers, `test_runs/` has `test_*.json` files with real URLs).
8. RESULTS: sample URLs shown to the user come from real test output.
9. STORAGE: `storage.py` and `scraper.py` are the canonical copies (the gate re-copies them); `main.py` streams through `emit()` and ends with `finalize(storage_type=args.storage_type)`; no `AWS_BUCKET_NAME`; no direct file writes in `main.py`.
10. CONCURRENCY: `gather()` or a worker pool; `CONCURRENCY` reads `CRAWLER_CONCURRENCY` with default 25; no barrier batching over a known list.
11. API_DISCOVERY: when `javascript_required` is true, `test_runs/api_discovery_*.json` exists with `decision` (`use_api` or `use_run_js`), `reason` and `evidence` set. `use_api` needs an `api_url` that was fetched through the Web API and a `main.py` that never renders.
12. PAGINATION_VALIDATED: `test_runs/pagination_validation_*.json` exists with verdict `working`. `broken` blocks shipping; `suspect` needs a decision from the crawler skill's step 4.
13. PAGINATION_TAIL (warning): the latest pagination validation has a `tail` record (rule 13).
14. CHAIN_ENDS (warning): the crawler calls `storage.chain_end()` (rule 15).

## Reference files

Read these with Read, by absolute path (never `cd` and `cat`):
- `${CLAUDE_SKILL_DIR}/TEMPLATES.md`: `main.py` Templates A and B, module signatures, requirements, Dockerfile, `.env` example.
- `${CLAUDE_SKILL_DIR}/TESTING.md`: test runs through `net.crawl_test`, the API discovery probe and the pagination validation through `net.exec`.
- `${CLAUDE_SKILL_DIR}/STORAGE.md`: the streaming sink, local/S3/Kafka backends and their environment variables.
