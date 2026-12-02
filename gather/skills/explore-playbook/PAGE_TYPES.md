# Page types, report formats and selector rules

## URL type classification

Use these categories for every page you explore.

### HOMEPAGE
- Entry point to the site.
- Multiple navigation options.
- Usually has featured content.

### HUB / CATEGORY
- Links to subcategories or sections.
- A grid or list of category links.
- Few or no actual items.

### LISTING
- Multiple items displayed (products, articles, jobs).
- Pagination present; sorting and filtering options.
- **Key for scale:** it contains many target URLs.
- **If JS-heavy:** it may use infinite scroll, "Load More" buttons, or load items through internal API calls. Look for embedded JSON or an API (`API_PROBING.md`) and note it in the plan.

### ITEM / DETAIL
- Single item focus.
- No outgoing navigation to similar items.
- **Usually the target** for data extraction.

### SEARCH / FILTER
- Query-based results; dynamic filtering.
- May be an alternative path to the items.

### PAGINATION
- Same as a listing but a different page number.
- Critical for discovering all items.

## Report format for each page

Use it in `notes.md`, and in chat for a page that changes which path you follow.

```
**Page analysis: <URL>**
**URL type:** CATEGORY | LISTING | ITEM | HUB | SEARCH | OTHER

**What I found on this page:**
- <X> links leading to <type> pages
- <Y> items visible
- Pagination: <type and what was seen>

**Possible paths from here:**
Path 1: <description> · <count> URLs · example <real URL> · leads to <type>
Path 2: ...
```

Then follow the most promising path yourself and say which in one line; never ask which path to follow. With Recommended settings the explore stage asks nothing: it says its `Pages` choice in one line after the plan. With Personalized settings its `AskUserQuestion` calls are its `Pages` question, after the plan is shown (the paths you did not take can become its other options, with real example URLs in the first option's `preview`), and `Page logic` where a page's own logic is ambiguous.

## Progress summary (periodically)

```
**Exploration progress:**
- Explored: Homepage → Categories → Bikes
- Explored: Homepage → Categories → Accessories
- Not yet explored: Homepage → Brands
- Not yet explored: Homepage → Sale
```

## Navigation path documentation

```
**Navigation path 1: Main category flow**
Homepage → Category hub → Subcategory → Listing → Product
URL pattern: / → /bikes → /road-bikes → /road-bikes?page=N → /product/<id>
Scale: ~15 categories × ~10 subcategories × ~50 products = ~7,500 products

**Navigation path 2: Brand navigation**
Homepage → Brands hub → Brand page → Listing → Product
URL pattern: / → /brands → /brand/<name> → /brand/<name>?page=N → /product/<id>
Scale: ~100 brands × ~200 products = ~20,000 products
```

Scale estimates are for chat and `notes.md` only. They never appear in the diagram or `plan.json` (`DIAGRAM.md` rule 1).

## Robust selectors

**Avoid:**
- auto-generated classes: `css-1r5bk`, `sc-Axj`, `MuiBox-root-123`;
- Tailwind utilities: `text-blue-500`, `flex-1`, `p-4`;
- inline styles or positional indexes.

**Prefer:**
- semantic attributes: `data-testid`, `itemprop`, `aria-label`, `role`, `id`;
- structural patterns: `article > div > h3 > a`, `.product-card a[href]`;
- URL patterns: `a[href*='/product/']`, `a[href^='/category/']`;
- text matching for structural landmarks.

Test candidates with `mcp__plugin_gather_lab__probe` (XPath by default, `css:` prefix for CSS) and record the ones that return the expected counts.

## Pagination priority

1. `rel="next"`: most reliable.
2. `aria-label` ("Next page").
3. Text content: "Next", "More", ">", "»".
4. URL pattern (`?page=`, `/page/`), but only when real links with that pattern were extracted.
