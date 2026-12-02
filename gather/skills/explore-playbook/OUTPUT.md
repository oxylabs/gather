# Explore output: plan.json, diagram.mmd, notes.md

Make one `lab.save_document(dataset, source, documents={...}, validate_plan=true)` call with the keys `explore/plan.json`, `explore/diagram.mmd` and `explore/notes.md`. Use the same tool for revised plans. `mcp__plugin_gather_lab__status` derives the explore stage from them.

## Pre-completion checklist

- [ ] All navigation paths to the target pages were looked for, not just the first.
- [ ] Every explored page has a URL type.
- [ ] URL patterns are documented for each path.
- [ ] Scale was estimated per path, **for chat and notes.md only**.
- [ ] The best path(s) for scalable crawling are chosen.
- [ ] `diagram.mmd` is written and contains **no numbers** (`DIAGRAM.md` rule 1).
- [ ] **Pagination URLs were extracted from HTML, not guessed.**
- [ ] **Pagination was validated**: page 2 differs from page 1 (overlap % computed), or it is reported as non-functional.
- [ ] **The tail was checked**: the last page and the page after it (`pagination.tail`), and whether the pager is capped (`pagination.cap`).
- [ ] **`expected_total` locates the site's own item count** (a selector, tested with `probe`), or `notes.md` says the site shows none.
- [ ] **If `javascript_required: true`, the API ladder was climbed** (`API_PROBING.md`: embedded JSON, a Web API replay). Usable APIs are in `crawl_plan.discovered_apis` with endpoint, response shape, a sample and the `replay` result; if none were found, `notes.md` says why.
- [ ] Locale, cookie-banner or variant differences that only a cookie or header would fix are in `needs_decision`, not in any file.

## Summary format (chat and notes.md)

```
**Exploration & plan summary**

I mapped <X> navigation paths to your target pages:
1. <Path 1 summary> - leads to ~<N> URLs
2. <Path 2 summary> - leads to ~<M> URLs

**Crawl strategy:** <brief description>
**Recommended path:** <recommendation and why>
```

Estimates are welcome here because they help the user validate your understanding. The plan message also lists the entry URLs, URL patterns, pagination method and how it ends (tail, cap), the item total the site shows and where (`expected_total`), estimated pages and URLs, whether JS is needed, and the Mermaid source of `diagram.mmd` (explore skill, step 5).

## plan.json

**No hardcoded page or item counts** that a code generator could turn into limits. Use descriptive strings instead.

```json
{
  "user_summary": "Discovered 3 navigation paths to product pages. Main path: category hierarchy, paginated listings, product URLs.",
  "site_info": {
    "base_url": "https://example.com",
    "site_type": "e-commerce",
    "javascript_required": false,
    "robots_txt": "https://example.com/robots.txt",
    "sitemaps": ["https://example.com/sitemap.xml"],
    "terms_url": null
  },
  "target_page_type": "product",
  "navigation_paths": [
    {
      "name": "Category hierarchy",
      "description": "Main navigation through the category structure",
      "recommended": true,
      "flow": ["Homepage", "Category hub", "Subcategory", "Listing", "Product"],
      "url_pattern_flow": ["/", "/categories", "/category/<slug>", "/category/<slug>?page=N", "/product/<id>"],
      "pagination": {
        "type": "numbered",
        "pattern": "?page=N",
        "strategy": "follow all pages until no next link",
        "validated": true,
        "validation_method": "Compared item URLs on page 1 vs page 2: 0% overlap",
        "tail": "repeats_last: the page after the last repeats it and still links a next page",
        "cap": "none: the last page number grows with the listing size"
      },
      "entry_points": ["https://example.com/categories"]
    }
  ],
  "page_types": [
    {"type": "category_hub", "purpose": "Links to all category pages", "example_urls": ["https://example.com/categories"], "discovery": "extract all category links from navigation"},
    {"type": "listing", "purpose": "Contains product URLs - key for discovery", "example_urls": ["https://example.com/road-bikes", "https://example.com/road-bikes?page=2"],
     "pagination_type": "numbered", "pagination_strategy": "follow next links until exhausted",
     "selectors": {"links": "a.product-link", "pagination": "a[rel='next']"}},
    {"type": "product", "purpose": "Final target page - URL collection endpoint", "example_urls": ["https://example.com/product/123", "https://example.com/product/456"]}
  ],
  "url_patterns": {"category_hub": "/categories", "category": "/category/<slug>", "listing": "/category/<slug>?page=<n>", "product": "/product/<id>"},
  "expected_total": [
    {"url": "https://example.com/category/road-bikes", "selector": "//h1/span[@class='count']",
     "note": "category heading 'Road bikes (N)'; counts products only"}
  ],
  "crawl_plan": {
    "summary": "One or two sentences describing the crawl strategy",
    "steps": [
      {"name": "Extract categories", "description": "Get all category links from the main navigation", "page_type": "homepage", "selector_strategy": "nav.main-menu a[href*='/category/']"},
      {"name": "Paginate listings", "description": "For each category, follow all listing pages until pagination ends", "page_type": "category", "selector_strategy": "a.product-link for items, a[rel='next'] for pagination"}
    ],
    "discovered_apis": [
      {"endpoint": "https://example.com/api/items?page=<n>&limit=50", "method": "GET",
       "triggered_by": "apiBase in /listing's __NEXT_DATA__",
       "response_shape": {"items_path": "items", "url_field_or_id": "slug", "pagination": {"type": "page_number", "has_next_field": "has_next"}},
       "sample_response": "{\"items\":[{\"id\":1,\"slug\":\"/product/widget\"}],\"has_next\":true,\"page\":1}",
       "replay": {"ok": true, "status_code": 200, "cache_path": ".dataset-builder/cache/<sha>.html"},
       "notes": "No auth required. Use directly instead of rendering listing pages."}
    ],
    "entry_points": [{"name": "Homepage", "url": "https://example.com", "type": "single"}],
    "output": {"type": "urls", "target": "product page URLs", "note": "URLs only - parsing is the parser stage's job"}
  },
  "recommended_crawl_strategy": "Start from /categories, follow all category links, paginate each listing to collect all product URLs",
  "declarative_discovery": null,
  "storage": {"type": "local"}
}
```

- `discovered_apis` is an empty list when none was found. Each entry has `replay`, the `net.fetch(mode="single")` result for its endpoint: `ok` (it returned the items), `status_code` and `cache_path`. An API the Web API cannot fetch (POST only, custom headers, cookies) keeps `"ok": false` and says why in `notes`.
- `site_info.sitemap_gz` (only when the sitemaps are `.gz`): `sibling` (the uncompressed `.xml` next to it is a sitemap) or `unreadable` (no sibling: the crawler discovers the URLs another way).
- `url_patterns[<target_page_type>]` is the item URL pattern, and quality control quarantines run pages whose URL it does not match. Write it from every item link on the listing pages you read, not only the few items you fetched, and keep it as general as they are: a `<placeholder>` for every part that varies, and no literal word that only some items have (`/produkte/<slug>` when some products live at `/<slug>/<id>`). The engine does not apply a pattern that misses a fixture URL, and keeps off-pattern pages that read like items.
- `declarative_discovery`: when a sitemap, a single listing pattern or a URL list covers all targets, propose it here in the `source.yaml` `discovery` format (`spec-format`); the crawler stage can then skip code generation. For a numbered family in a mixed index, keep the index URL in `sitemaps` and copy the discovery group's `pattern` into `sitemap_pattern`. Keep the shard list out of the plan.
- No `expected_count`, `total_pages_estimate`, `estimated_total` or similar numeric limits. The crawler discovers everything dynamically.
- `expected_total` is the exception that proves the rule: it says **where** the site shows its count (one entry per entry listing; the counts are summed), never the count itself. The crawl test reads it live and the run compares discovery with it. Say in `note` whether the count includes items discovery leaves out (accessories, other categories); the crawler then reports those with `storage.drop()`. Empty list when the site shows no count.

## notes.md

A short human summary: the summary block above, estimates, dead ends, pages that were unreadable, open questions, and terms notes.
