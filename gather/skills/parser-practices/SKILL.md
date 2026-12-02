---
name: parser-practices
description: Best practices for writing, implementing or debugging HTML field parsers with Python and lxml - parse_<field>.py contract, XPath rules, data-source priority, raw vs rendered HTML, generalization, stubs for absent data and how fields are validated. Use when writing parser code or XPath.
user-invocable: false
paths: "**/fields/**/*.py"
---

# Parser development best practices (Python + lxml)

## Non-negotiable rules

1. **One field per module.** `parser/fields/<field>/parse_<field>.py` defines
   ```python
   def parse_<field>(html_text: str, url: str = ""):
       ...
   ```
   The dispatcher always passes both arguments. Ignore `url` unless the field is the page URL or derived from it (`urljoin(url, href)` for links).
2. **Imports:** the standard library and `lxml` only (`re`, `json`, `datetime`, `decimal`, `urllib.parse`, ...). No `bs4`, no `requests`, no network, no file access, no relative imports. The module is executed in a bare namespace, exactly as in the assembled `parser.py`, so it must import everything it uses: `from lxml import html, etree`. `html` there is `lxml.html`; it is not predefined, and the stdlib `html` module is no substitute (it has no `fromstring`). A missing import fails the gate with `NameError: name 'html' is not defined`. The module must be importable as-is: no test code, no `if __name__` block.
3. **Never edit `parser/parser.py`.** `mcp__plugin_gather_lab__assemble` generates it from the field modules; edits there are overwritten.
4. **Return the schema type directly.** A list field returns a list, not `{"rows": [...]}`. Strings are plain text: whitespace normalised, no markdown.
5. **Work on raw and rendered HTML when possible.** Prefer **raw** HTML (faster, cheaper, more reliable). Depend on rendered HTML only when the data is not in the raw page. The engine decides `requires_js` per field from validation; never declare it yourself.
6. **Do not overfit to the sample pages.** The parser runs on thousands of pages you have never seen (Generalization below).
7. **Validation is external and deterministic.** `mcp__plugin_gather_lab__validate` with `kind: "field"` imports your module and runs it on every fixture, raw and rendered. A hard failure is an exception, or `None` on both variants of a page whose expected value is non-empty (empty means null, `[]` or an object whose values are all null). Comparison is lenient: whitespace is normalised, numbers have 0.5% tolerance, and more array items than expected is fine.
8. **Expected values are a reference, not the truth.** They came from a truncated page view; arrays may be cut ("Showing X of Y"). The user's instructions override them.

## Data source priority

The visible DOM is the ground truth. Use it to decide what is correct, then pick the most robust source.

1. **Visible DOM content**: highest priority.
2. **`data-*` attributes**: usually stable and context-specific.
3. **Microdata** (`itemprop`, `itemscope`).
4. **Meta tags** (`<meta property="og:...">`), e.g. the canonical URL.
5. **JSON-LD** (`<script type="application/ld+json">`): cross-check against the DOM. Parse it, and any hydration blob, with `json.loads(text, strict=False)`: raw newlines and tabs inside strings (review texts, descriptions) are common, and the default strict parser rejects the whole block.

## XPath best practices

**Do:**
- use semantic attributes: `//span[@itemprop='price']`, `//div[@data-product-id]`;
- anchor to stable identifiers: `id`, `data-*`, `itemprop`, `role`, ARIA;
- use `contains(@class, 'value')` for class matching;
- keep selectors short, 2-3 levels deep;
- use `normalize-space()` for text and `urljoin(base_url, href)` for links; guard list results;
- combine strategies: DOM first, then JSON-LD or meta as a fallback.

**Don't:**
- use positional paths (`//div[3]/span[2]`) or deep paths;
- match generated class names (`css-1a2b3c`): they change on every build;
- index list results without guards (use `normalize-space()` or check the length);
- match exact text for data (`//span[text()='$449.00']`); exact text is only for structural landmarks.

## Extraction patterns

**Fallback (DOM → meta → JSON-LD):**
```python
price_el = tree.xpath('//*[@itemprop="price"]/@content | //*[contains(@class,"price")]/text()')
price = price_el[0].strip() if price_el else None
if not price:
    price = tree.xpath('//meta[@property="product:price:amount"]/@content')
    price = price[0] if price else None
if not price:
    for script in tree.xpath('//script[@type="application/ld+json"]'):
        try:
            data = json.loads(script.text_content(), strict=False)  # raw newlines inside strings are common
            price = data.get('offers', {}).get('price')
            if price: break
        except json.JSONDecodeError:
            continue
```

**Lists:**
```python
items = tree.xpath('//ul[contains(@class,"product-list")]/li')
for item in items:
    name = item.xpath('normalize-space(.//h2)')
    price = item.xpath('normalize-space(.//span[contains(@class,"price")])')
    link = item.xpath('.//a/@href')
    result.append({"name": name, "price": price, "url": urljoin(base_url, link[0]) if link else None})
```

## Generalization: do not overfit to sample pages

**Don't:**
- hardcode URLs, path segments or product IDs as conditions (`if '/p2411642.html' in html_text`);
- hardcode text from the expected output as dict keys or branch conditions (e.g. `SPACE_MAP = {"Fit on the bike": "  "}`);
- write per-URL routing (`if url == X: method_a() else: method_b()`): pick one method that works for all pages;
- use magic numbers derived from sample data (`if len(items) > 12`).

**Do:**
- when two pages return a field differently, pick the most robust, structured source (JSON-LD > data props > DOM class) and use it everywhere;
- keep small lookup tables only for stable site-wide constants (currency symbols, a known status vocabulary);
- when pages differ, branch on a structural DOM difference (an element's presence, a class), not on content strings.

## Locating the data

1. If an expected value is non-empty (not null, `[]` or an all-null object), take a short unique substring of it (5-20 characters) and find it with `mcp__plugin_gather_lab__probe` (for example `//*[contains(text(), 'Trail Runner')]`) or the `markdown`/`simplified` views of `mcp__plugin_gather_lab__page`.
2. Inspect the containing element's attributes (`mcp__plugin_gather_lab__page` view `simplified` with an offset, or a probe on the parent) and build a minimal XPath.
3. Check `fixtures/field_hints.json`: a user hint (`{url, xpath}`) is a starting point, but click hints are positional and must be generalised.
4. A page without an expected line still counts: the code must behave on **every** fixture.

## When a field cannot be extracted

After genuinely searching every fixture, raw and rendered (2-3 probes with different keywords, surrounding elements, JSON-LD and microdata), if the data is simply not present, write a stub:

```python
def parse_<field>(html_text: str, url: str = ""):
    return None
```

and explain in your final message which pages and selectors you checked and why the field is absent. Don't keep retrying once absence is confirmed. A `null` expected value means that page lacked the data, not that every page does.

## Judging results

Don't use strict equality. After running, compare actual and expected yourself:
- only whitespace, newline or formatting differences: **pass**, stop iterating;
- data clearly missing, from the wrong element, or a different value: **fail**, fix it;
- **numbers:** a difference beyond rounding (over 0.5%) is a real failure: the parser reads the wrong element. `58.8` vs `69.99` is a failure.

Keep functions minimal: no unnecessary helpers, no fallback chains for values that are always null.
