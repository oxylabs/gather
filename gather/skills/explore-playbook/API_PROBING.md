# Finding the data behind JS-heavy pages while exploring

Many modern sites load listings, search results or product data through internal API calls. When one exists and the Web API can fetch it, it is the best crawl strategy: faster and more reliable than parsing rendered HTML. Find it while exploring and put it in the plan so the crawler stage can use it directly.

## When to probe

Climb the ladder below when you see signs of dynamic loading:
- loading spinners before content appears;
- infinite scroll or "Load More" buttons;
- filtering or sorting that updates items without a page reload;
- SPA fingerprints (React, Vue, Next.js, Nuxt);
- the plain fetch returns a thin shell without the listings you expected.

## The ladder: simplest first

Stop at the first rung that answers where the item URLs (or IDs) and the next page come from.

### 1. Plain fetch

`net.fetch(mode="explore")` fetches without rendering first. If the `links` view of the page already lists the items and the pager, JS is not needed: `javascript_required: false`, and you are done.

### 2. Rendered once (`run_js`)

Explore mode renders once by itself when the plain page is thin; the result says `rendered: true`. Items that show up only now mean `javascript_required: true`. Rendered HTML that holds items and a working pager is a valid crawl (`use_run_js`), but keep climbing: an API is faster per page and steadier.

### 3. Embedded JSON

Many JS sites ship their first page of data inside the HTML. Grep the result's `cache_path` (raw and rendered), or run `mcp__plugin_gather_lab__probe(dataset, source, selector="re:__NEXT_DATA__|__NUXT__|__INITIAL_STATE__|__APOLLO_STATE__|application/ld\\+json", stems=[<cache_path>])`. Look for:
- item URLs, slugs or IDs, and a total (`totalCount`, `nbHits`) for `expected_total`;
- the API base URL, a build ID (`buildId` in `__NEXT_DATA__` gives `/_next/data/<buildId>/<path>.json`) or a search key;
- pagination fields (`page`, `cursor`, `hasNextPage`).

A URL found here is a candidate for rung 4. Evidence: `embedded`. Never open the page in a browser (Playwright, a local Chrome or any other) to watch its network calls: the plugin has none.

### 4. Replay through the Web API (required)

An API is only usable by the crawler if the Web API can fetch it. Replay the candidate:

```
mcp__plugin_gather_net__fetch(dataset="<ds>", source="<src>", mode="single", urls=["https://target-site.com/api/items?page=2&limit=50"])
```

`mode="single"` never escalates, so this is one plain request while `fetch.render` is `auto`. The host must be in the source's `domains`. The body lands in the explore cache: read it with `mcp__plugin_gather_lab__page(dataset, source, stem_or_url=<cache_path>, view="digest")`, Grep the `cache_path`, or `probe` it with a bounded `re:` regex (`[^<>]{0,200}`, never `[^<>]*`: an unbounded one is quadratic on a long body and stopped after 10 s). Never refetch to see more of it.

The replay works when it returns the same items the page shows, and page 2 differs from page 1 (the overlap rule). It does not work when the API answers 401/403, or needs a POST body, custom headers (CSRF token, API key header) or cookies: the Web API sends a plain GET only, so the crawler can't use it.

### 5. The decision

Write the outcome into the plan (below) and say it with the plan. The crawler stage saves it as `crawler/test_runs/api_discovery_<ts>.json`, which `lab.validate(kind="crawler")` checks:

```json
{"decision": "use_api", "reason": "listing data comes from /api/items; the Web API replay returned the same 48 items",
 "evidence": "embedded", "api_url": "https://target-site.com/api/items?page=2&limit=50"}
```

- `decision`: `use_api` (a replayed API; `api_url` must be the URL replayed in rung 4, and `main.py` must not render) or `use_run_js` (rendered HTML).
- `reason` and `evidence` (`embedded` or `none`) are required.

## What to look for

JSON endpoints that return item data:
- URL patterns `/api/`, `/graphql`, `/search`, `/feed`, `/v1/`, `/v2/`, `/ajax/`, `/_next/data/`;
- a body starting with `{` or `[`;
- item-like fields (`items`, `results`, `products`, `jobs`, `data.edges.node`);
- pagination signals (`page`, `has_next`, `cursor`, `total`, `offset`).

Before you give up on an opaque API: compare several calls, read field names in a sample, and check whether a GET variant exists (many search APIs take the same parameters in the query string). A hard-to-read API is often worth more time than a broken HTML crawler.

## Locale, cookie banners and variants

The Web API sends no custom headers or cookies. When page content depends on locale, currency, a cookie banner or an A/B variant:
- prefer a URL that carries the choice (`/de/`, `?currency=EUR`, a country subdomain) and the source's `geo_location`;
- compare the default page with the localized one and flag differences in the plan;
- when only a cookie or header works, put it in `needs_decision` in the plan, with what it changes and which variant the Web API gets. Never write cookies or session tokens into `source.yaml`, `plan.json` or chat.
