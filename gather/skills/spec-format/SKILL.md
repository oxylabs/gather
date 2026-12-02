---
name: spec-format
description: File layout and formats of a Gather workspace - dataset.yaml, source.yaml (site, target, serp kinds), schema.json rules, explore plan files, fixtures, expected files and runs. Load when creating or editing any spec file.
user-invocable: false
---

# Workspace and spec format

## Non-negotiable rules

1. Specs are plain files under `datasets/<dataset>/`. `.dataset-builder/` holds engine state (ledger, cache, runs, approvals) and is gitignored. Use `lab.save_document` for dataset and source specs, the README and exploration documents. Use `lab.session` for the profile and drafts.
2. Both spec files carry `spec_version: 1`.
3. Never write `parser/parser.py`: `mcp__plugin_gather_lab__assemble` generates it from `parser/fields/`.
4. Never write `page_N_expected.txt`: only `mcp__plugin_gather_lab__expected` writes expected files, with headers stamped from `url_map.json`.
5. Never put credentials in any file under `datasets/`. Generated code reads `OXYLABS_WEB_API_KEY` from the environment.
6. Dataset and source ids are lowercase slugs (`[a-z0-9-]`), for example `running-shoes-de` and `zalando-de`.
7. After editing a spec file, run `"${CLAUDE_PLUGIN_ROOT}/scripts/gather" migrate`: it reads every `dataset.yaml` and `source.yaml`, prints each invalid one with its error and exits 1. `mcp__plugin_gather_lab__status` does not validate specs (an invalid `target` source is reported as a `site` source); it marks downstream stages stale when their inputs changed.

## Layout

```
<workspace>/
  datasets/<dataset>/
    dataset.yaml  schema.json  README.md
    sources/<source>/
      source.yaml
      explore/{plan.json, diagram.mmd, notes.md}
      crawler/{main.py, scraper.py, storage.py, navigation.py, discovery_spider.py, requirements.txt, Dockerfile, test_runs/}
      fixtures/{url_map.json, page_N.html.gz, page_N_rendered.html.gz, page_N.md, page_N_expected.txt, field_hints.json, selections.jsonl, screenshots/<stem>.png, target/}
      parser/{parser.py (generated), parser_config.json, eval.json, fields/<field>/parse_<field>.py}
      map.py                       # target and serp sources only
  exports/<dataset>-<YYYY-MM-DD>[-N].<format>   # the result file of `gather export --run` (visible, never overwritten); the standalone project is exports/<dataset>/project[-N]/
  .dataset-builder/                # engine state, gitignored
    sessions/<host>-<id>/          # session profile, drafts, active dataset and UI
    state.json  ledger.jsonl  lock  cache/<sha>.{html,json,png}  estimates/
    crawl_test/<source>/run_<ts>/{meta.json, log.txt, discovered.jsonl}
    runs/<run_id>/{snapshot/, run.json, progress.json, out/<source>.jsonl, observations.jsonl, raw/, STOP, export.json}
```

## dataset.yaml

```yaml
spec_version: 1
name: running-shoes-de
schema: schema.json
entity: {keys: [gtin, [brand, mpn], canonical_url]}   # exact keys only; used by observations and export dedupe
outputs: [csv]                                         # the result file's format(s); csv unless the user asked for more
sources: [zalando-de, amazon-de]
```

## source.yaml: kind `site` (crawler plus parser)

```yaml
spec_version: 1
id: zalando-de
kind: site
start_url: https://www.zalando.de/
domains: [www.zalando.de]
fetch:
  provider: webapi              # the Oxylabs Web API
  geo_location: DE              # ISO-2 from the TLD (sent as `location`); omit for brand TLDs
  user_agent_type: null         # desktop | mobile (sent as `device`); desktop by default
  render: auto                  # auto until the parser stage pins html (sent as `run_js: true`) or null
discovery: {strategy: code, entry: crawler/main.py}   # or sitemap | listing | url_list
extract: {parser: parser/parser.py}
compliance: {terms_url: null}
preferences:                    # optional crawl preferences (the app's setup wizard); all keys optional strings
  page_type: Product Pages      # Product Pages | Product Listing Page | Other
  page_type_other: null         # what to collect when page_type is Other
  category: Running shoes       # stay inside one category
  navigation_hints: "?page=N links at the bottom of listings"
```

There are no header, cookie or browser-action keys: the Web API has none (any other `fetch` key is refused).

An unknown key under `preferences` fails validation. The explore stage plans for `page_type` and takes it as its recommendation for `Pages` (decided with Recommended settings, asked with Personalized settings); explore and crawler follow `category` and `navigation_hints`.

Declarative discovery, used instead of a generated crawler when it covers the target pages:

```yaml
discovery: {strategy: sitemap, sitemaps: [https://shop.example/sitemap-products.xml], url_pattern: "/p/"}
# Mixed index: select direct children with the group pattern returned by net.fetch.
discovery: {strategy: sitemap, sitemaps: [https://shop.example/index.xml], sitemap_pattern: "https://shop.example/lt/products-{n}.xml", url_pattern: "/p/"}
discovery: {strategy: listing, entry_points: [https://shop.example/c/shoes], item_selector: "//a[contains(@href,'/p/')]/@href", next_selector: "//a[@rel='next']/@href"}
discovery: {strategy: url_list, file: urls.txt}
```

## source.yaml: kind `target` (a Web API dedicated scraper, parsed JSON, plus `map.py`)

`endpoint` is the path after `/v1/scrape/` (`amazon/product`, `amazon/search`, `walmart/product`, `google/shopping/search`, ...; `mcp__plugin_gather_net__scrapers` lists them with their parameters, which `params` must match). `params.pages` is refused: one result page per request, `discovery.pages` fetches each with `start_page`. The old `wsa_source` key is refused: it was renamed to `endpoint`. An item that is a query (an ASIN, a keyword) is posted as `query` to the endpoint; an item that is an http(s) URL is posted as `url` to the endpoint's target (`amazon`), which picks the parser from the URL; targets without such a route (`allegro`, `media/youtube`, ...) take queries only. `geo_location` is a country code, except on `amazon*` endpoints, where it is a postal code of the marketplace's country.

```yaml
spec_version: 1
id: amazon-de
kind: target
fetch: {provider: webapi, geo_location: null}   # amazon*: a postal code such as "10115", or null
discovery: {strategy: target_search, endpoint: amazon/search, params: {domain: de}, queries: ["laufschuhe herren"], pages: 5}
extract: {endpoint: amazon/product, params: {domain: de}, map: map.py}
```

## source.yaml: kind `serp`

```yaml
spec_version: 1
id: google-de
kind: serp
fetch: {provider: webapi, geo_location: DE}
discovery: {strategy: url_list, queries: ["laufschuhe test"], pages: 2}
extract: {endpoint: google/search, params: {domain: de}, map: map.py}
```

## schema.json rules (ported from the app's schema generator and validator)

- JSON Schema; the top level is an object with non-empty `properties`.
- Field types: string, number, integer, boolean, array of strings or numbers, array of objects, and nested objects. Every object has at least one property. Every array has one typed `items` schema.
- Not allowed: `anyOf`, `oneOf`, `allOf`, `not`, `const`, `pattern`, `patternProperties`, `prefixItems`.
- A list is an array directly: `"items_list": {"type": "array", "items": {...}}`. Never wrap an array in a one-property object (`{"rows": [...]}`) unless the user describes other properties next to it.
- URL fields get `"format": "uri"`. Prices and counts are numbers.
- Add a short `description` when it separates similar fields; descriptions drive sample extraction.
- **No JSON-Schema `required`.** Required-ness goes into `x-required: [field, ...]`. `required` makes extractors and coders invent phantom values; the engine strips it anyway.
- Field names are snake_case and generic (`price`, not `zalando_price`).
- Pasted schemas wrapped in `{"openapi_schema": ...}`, `{"json_schema": ...}` or `{"schema": ...}` are unwrapped first.

## Explore output (`explore/`)

- `plan.json`: the structured crawl plan (format in `${CLAUDE_PLUGIN_ROOT}/skills/explore-playbook/OUTPUT.md`).
- `diagram.mmd`: Mermaid flowchart of the crawl, no numbers in it (`${CLAUDE_PLUGIN_ROOT}/skills/explore-playbook/DIAGRAM.md`).
- `notes.md`: a short human summary, estimates and open questions. Estimates belong here and in chat, never in `plan.json` or the diagram.

`mcp__plugin_gather_lab__status` derives the explore stage from these files; there is no "complete step" call.

## Fixtures

- `url_map.json`: `{url: {page_stem, has_raw, has_rendered, fetched_at, profile}}`.
- `page_N.md`: the sample extractor's input, exactly the app's: a `source_url: <url>` line, the markdown of the rendered variant (raw when there is none), then a `<structured_data>` block. Read it whole.
- `screenshots/<stem>.png`: the screenshot from a fetch with `png`.
- The explore cache `.dataset-builder/cache/<sha>.html` is uncompressed, so Grep works on it; `<sha>.png` sits beside it. `net.fetch` returns these paths (`cache_path`, `png_path`).
- `page_N_expected.txt`: line 1 `source_url: <url>`, line 2 `source_file: page_N_rendered.html`, then pretty JSON.
- `field_hints.json`: `{field: [{url, xpath, note}]}`. Hints are kept across turns and never reset to `{}`.

## Provenance on every record

`_source, _url, _fetched_at, _run_id, _extractor_version, _geo`. `_extractor_version` is the run snapshot's hash.
