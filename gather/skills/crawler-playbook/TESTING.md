# Testing the crawler

## How code runs

Generated code never runs through Claude's Bash: there is no Web API key there. Two tools run it, with `OXYLABS_WEB_API_KEY` injected into their subprocess only:

- **Every crawler test run goes through `mcp__plugin_gather_net__crawl_test(dataset, source, max_pages, max_urls)`.** It asks nothing. Use `max_pages=1, max_urls=10` while coding and `max_pages=3, max_urls=50` as the end-to-end test before the gate. It runs `main.py` with `OUTPUT_DIR` set to a fresh run folder, parses the progress lines, records `meta.json` and returns the URLs found, `sample_urls` and `log_tail`. Every Web API request the crawler makes (retries included) counts against the test's request cap, `2 × max_pages + 5` (one retry per page and a few probes); past it scraper.py answers FAILED `request cap reached`, and the result's `refused` counts those calls. Parser fixtures are picked only from the latest successful crawl test.
- **`mcp__plugin_gather_net__exec` is only for the two probes the gate reads:** the API discovery probe (when JS is required) and the pagination validation, both below. It runs any command with the key, so every call stops for the host's own prompt: never use it for `main.py` or a function test.

```
mcp__plugin_gather_net__exec(
  dataset="<ds>", source="<src>",
  cmd="python test_runs/validate_pagination.py",
  cwd="crawler", max_seconds=300)
```

- Never `pip install` anything; the engine's interpreter already has `httpx`, `beautifulsoup4` and `lxml`.
- Don't lower `CONCURRENCY` to throttle tests: a 1-page test never opens 25 connections anyway. Hardcoding `CONCURRENCY = 3` ships a crawler that is about 8x too slow, and nothing raises it later.

## For every function you write

1. Write the code.
2. Check its selectors offline with `mcp__plugin_gather_lab__probe` against the explore cache.
3. Run `crawl_test` with `max_pages=1, max_urls=10`; its `sample_urls` and `log_tail` show whether the function works. The gate's `tests` check counts a successful crawl test that found URLs.
4. Show the user 5-10 real URLs from that output.
5. If it fails or comes back empty, iterate: read the error, fix the code, run again.

Never fabricate or invent sample output.

Explore-cache HTML is for quick selector checks only (`lab.probe`); `main.py` always fetches live pages with `fetch_page()`.

## API discovery decision (required when `javascript_required` is true)

Write it **before** writing crawl logic. The Web API has no network capture: APIs come from the plan's `crawl_plan.discovered_apis` (found by the explore stage in the page's own JSON, then replayed through the Web API) or from the page HTML. To see what the Web API returns for a JS listing, run a small probe through `net.exec`:

```python
# crawler/test_runs/probe_js.py: item links in the plain vs rendered listing, and embedded JSON blocks
import asyncio, json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scraper import PageStatus, fetch_page
from discovery_spider import extract_item_urls  # or your equivalent

async def probe(url: str):
    plain, rendered = await asyncio.gather(fetch_page(url), fetch_page(url, params={"render": True}))
    for name, r in (("plain", plain), ("rendered", rendered)):
        html = r.html_content or ""
        items = extract_item_urls(html, url)["items"] if r.status == PageStatus.OK else []
        blocks = re.findall(r'<script[^>]*(?:id="__NEXT_DATA__"|type="application/(?:ld\+)?json")', html)
        apis = sorted(set(re.findall(r"[\"'](/(?:api|graphql|v\d)/[^\"'\s]{0,120})", html)))[:10]
        print(json.dumps({"variant": name, "status": r.status, "items": len(items), "json_blocks": len(blocks),
                          "api_paths": apis}), flush=True)

asyncio.run(probe("https://target-site.com/listing"))
```

Then save the probe report through `lab.validate(dataset, source, kind="crawler", name="test_runs/api_discovery_<ts>.json", implementation=<report object>)`. Use a timestamp such as `20261123T145600Z`. The crawler gate checks the saved report:

```json
{
  "probed_url": "https://shop.example/c/shoes",
  "decision": "use_api",
  "reason": "GET /api/products?category=shoes&page=N returns 48 items and totalPages; it replays through the Web API",
  "evidence": "embedded",
  "api_url": "https://shop.example/api/products?category=shoes&page=1"
}
```

- `decision`: `use_api` or `use_run_js`.
- `reason`: one sentence, with the numbers you saw.
- `evidence`: `embedded` (the data or the API URL is in the page itself: `__NEXT_DATA__`, `application/ld+json`, an inline config) or `none` (no API found).
- `api_url`: required for `use_api`.

| Condition | Decision | Action |
|---|---|---|
| A GET endpoint returns items and pagination info, and it was fetched through the Web API (`discovered_apis[].replay`, or the main conversation's `net.fetch(mode="single")`) | `use_api` | Template B: call `api_url` with `fetch_page`, no rendering |
| No replayable API, but the rendered HTML or its embedded JSON holds the item links | `use_run_js` | Template A with `FETCH_PARAMS = {"render": True}` |
| Neither: the items need clicks or scrolling, or the API needs cookies, headers or POST | none | Report back with why the Web API can't reach the items; never write a browser crawler |

An API URL that was never fetched through the Web API fails the gate: return it to the main conversation, which replays it with `mcp__plugin_gather_net__fetch(dataset=<ds>, source=<src>, urls=[<api_url>], mode="single")`. If the shape looks complex, read the replayed body (`mcp__plugin_gather_lab__page`): field names often reveal the structure (`items`, `results`, `products`, `data.edges.node`). When a sample's meaning is open (which block is the item list), end with a `NEEDS_DECISION` block: the main agent decides, or with Personalized settings asks `Page logic`; subagents never ask the user.

## Pagination validation (mandatory)

200 is not enough: many sites return page 1 for `?page=2` or the homepage for `?page=999`. Fetch pages 1 and 2 and compare the extracted URL sets. Then test the **tail**: the last page the pager links and the page after it (its own next link, or the pager's URL pattern with the next number: a probe, never a URL the crawler uses). Pages 1 and 2 say nothing about how a listing ends, and a site that repeats its last page forever, or shows page 1 again, needs a stop rule. Save `crawler/test_runs/pagination_validation_<ts>.json`.

```python
# crawler/test_runs/validate_pagination.py
import asyncio, json, os, sys
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scraper import PageStatus, fetch_page
from discovery_spider import extract_item_urls  # or your equivalent

FETCH_PARAMS = {}  # the same params as main.py, e.g. {"render": True} for a Strategy 3 crawler

def items(resp, url) -> set:
    return set(extract_item_urls(resp.html_content, url)["items"]) if resp.status == PageStatus.OK else set()

async def validate_pagination(page_1_url: str, page_2_url: str, last_page_url: str, beyond_url: str):
    r1, r2, r_last, r_beyond = await asyncio.gather(*(fetch_page(u, params=FETCH_PARAMS) for u in (
        page_1_url, page_2_url, last_page_url, beyond_url)))
    if r1.status != PageStatus.OK or r2.status != PageStatus.OK:
        raise RuntimeError(f"Pagination probe fetch failed: {r1.status}, {r2.status}")

    urls_1, urls_2 = items(r1, page_1_url), items(r2, page_2_url)
    last, beyond = items(r_last, last_page_url), items(r_beyond, beyond_url)
    # how the listing ends: the crawler's stop rule must end the chain at the page after the last
    beyond_kind = ("not_found" if r_beyond.status == PageStatus.NOT_FOUND else "empty" if not beyond
                   else "repeats_last" if beyond <= last else "repeats_first" if beyond <= urls_1 else "new_items")
    overlap = urls_1 & urls_2
    overlap_pct = (len(overlap) / max(len(urls_1), 1)) * 100
    verdict = "working" if overlap_pct < 10 else ("suspect" if overlap_pct <= 50 else "broken")

    result = {
        "page_1_url": page_1_url, "page_2_url": page_2_url,
        "page_1_count": len(urls_1), "page_2_count": len(urls_2),
        "overlap_count": len(overlap), "overlap_pct": round(overlap_pct, 1),
        "verdict": verdict,
        "page_1_sample": sorted(urls_1)[:5], "page_2_sample": sorted(urls_2)[:5],
        "tail": {"last_page_url": last_page_url, "beyond_url": beyond_url, "last_count": len(last),
                 "beyond_count": len(beyond), "beyond": beyond_kind},
    }
    out_dir = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(out_dir, f"pagination_validation_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
    with open(path, "w") as f:
        json.dump(result, f, indent=2)
    print(f"Pagination verdict: {verdict} ({overlap_pct:.1f}% overlap) -> {path}", flush=True)

# page_2_url must be a link extracted from page 1, never a guessed pattern; last_page_url is the pager's last link
asyncio.run(validate_pagination("https://example.com/c/shoes", "https://example.com/c/shoes?page=2",
                                "https://example.com/c/shoes?page=53", "https://example.com/c/shoes?page=54"))
```

The `tail.beyond` value says how the listing ends:

| `beyond` | Meaning | What the crawler must do |
|---|---|---|
| `not_found`, `empty` | the page after the last does not exist or lists nothing | the templates end the chain there |
| `repeats_last` | the site repeats its last page under every higher number | the templates end the chain at the first page that adds no new item; keep that rule |
| `repeats_first` | the site shows page 1 again | same rule; never follow the pattern past the pager's last page |
| `new_items` | the "last" page was not the last: the pager shows only part of it | find the real last page (page 5 often reveals more numbers), then test again |

If the pager shows no last page (a "load more" button, an endless "next"), set `last_page_url` to the deepest page you reached by following next links, and say so in the crawler's report.

| Overlap | Verdict | Action |
|---|---|---|
| under 10% | working | proceed |
| 10-50% | suspect | inspect the extracted URLs; the crawler skill's step 4 decides |
| over 50% | broken | **stop.** Do not ship. Retry API discovery, find another mechanism (`rel="next"`, category breakdown), or report the failure |

A `broken` verdict strongly suggests an API (Strategy 2) is the right path. Template B validates the same way: page 2 of the API must return different item IDs than page 1.

## Rules

- Never fabricate output; every URL shown comes from a real run.
- Always `flush=True` on `print()`.
- Test result files in `test_runs/` start with `test_`, `api_discovery_` or `pagination_validation_`.
