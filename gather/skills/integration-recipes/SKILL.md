---
name: integration-recipes
description: Knowledge for integrating Oxylabs Web API acquisition into an existing codebase in its own stack - Web API client contract, retries and status handling, concurrency, extraction per field, the evaluate --cmd conformance CLI, fixture-based tests, secrets and production patterns. Python and TypeScript recipes. Load in integrate mode.
user-invocable: false
---

# Integration recipes (any stack)

These are recipes, not generators: write code in the repo's own language, HTTP client, test framework and conventions. Python and TypeScript are covered in `${CLAUDE_SKILL_DIR}/PYTHON.md` and `${CLAUDE_SKILL_DIR}/TYPESCRIPT.md` (Read them by absolute path); for Go, Java or Ruby apply the same contract with the repo's idioms.

## Non-negotiable rules

1. **Secrets from the environment only:** `OXYLABS_WEB_API_KEY` (a Web API key, sent as `Authorization: Bearer`; Web Scraper API username/password credentials do not work). Optional `OXYLABS_BASE_URL` (default `https://webapi.oxylabs.io`) for tests. Read them through the repo's secret mechanism (settings class, config module, vault client); never commit them; add `.env*` to `.gitignore` and `.dockerignore`.
2. **Status handling (bug fixes over the old app, keep them):**
   - the target site's status is `results[0].metadata.statuses.http_request.code`: 2xx with content → ok; 404/410 → not found (drop the URL); any other 4xx/5xx → failure, **never parse an error page as data**;
   - HTTP 202, or `state`/`status` `pending`: poll `GET /v1/async/scrape/<request_id>` (`metadata.request_id`) every few seconds until `done`;
   - retry HTTP 408, 429, 5xx, timeouts and `state: faulted` with jittered backoff (at most 3 attempts);
   - 429 with a `title` containing `QUOTA`, or 429s that last over 30 s, means the Web API quota is used up: stop the run (resumable);
   - never retry HTTP 400/404/405/413 (bad request: report `title` and `errors[].pointer`), 401 (key rejected: fail loudly naming the env var) or 403 (the key is not entitled to that endpoint).
3. **Geo:** `location` is the ISO-2 `geo_location` from the URL's TLD; no geo for brand TLDs (`.io`, `.ai`, `.co`, `.me`, `.app`, ...); none for Amazon URLs on generic `/v1/scrape` (it wants a postal code). `amazon*` endpoints take a postal code, every other endpoint a country code. Use the pinned value from `source.yaml` when set.
4. **Same fetch profile as the build:** `run_js: true` only when the source's `fetch.render` is pinned to `html`, otherwise `run_js: false` (send it explicitly); `device` from `user_agent_type` (`desktop` or `mobile`); `location` as above. Never escalate at runtime; a thin or blocked page is a failure record. The Web API has no headers, cookies or browser actions.
5. **Concurrency** through one semaphore/pool sized from configuration (default 8-25), never barrier batches. Stop the whole run on an auth failure or exhausted quota.
6. **Extraction per field**, mirroring the field modules: one small function per schema field, each wrapped so one failing field yields `null` rather than failing the record. Use the repo's HTML library (lxml, cheerio, goquery, jsoup, nokogiri); XPath rules from `parser-practices` apply.
7. **Conformance CLI.** Expose an extractor command that takes `--html <file> --url <url>` and prints one JSON object (or a list for listing schemas) on stdout. The plugin checks it with `mcp__plugin_gather_lab__evaluate(dataset, source, cmd="<command>")`: tolerant comparison against the approved expected data, per-field precision, recall and F1.
8. **Tests in their framework** read the fixtures (`fixtures/page_N_rendered.html.gz` or raw, plus `page_N_expected.txt`: line 1 `source_url:`, line 2 `source_file:`, then JSON). No network in unit tests.
9. **Live smoke tests** (1-3 requests) only through `mcp__plugin_gather_net__exec`, which injects `OXYLABS_WEB_API_KEY` into that subprocess. Follow the `start` skill if the plugin needs a key.
10. **Idempotent writes:** upsert by the entity keys from `dataset.yaml` (`entity.keys`); keep provenance columns (`_source, _url, _fetched_at, _run_id, _extractor_version, _geo`).

## Web API request and response

```
POST {OXYLABS_BASE_URL}/v1/scrape                # Authorization: Bearer <OXYLABS_WEB_API_KEY>
{"url": "https://shop.example/p/1", "output": ["html"],   # ["html", "screenshot"] only when requested (needs run_js)
 "run_js": true, "location": "DE", "device": "desktop"}

200 → {"state": "done",
       "results": [{"html": "<html>...",
                    "metadata": {"url": "<final url>", "statuses": {"http_request": {"code": 200}}}}],
       "metadata": {"request_id": "..."}}
202 → {"state": "pending", "metadata": {"request_id": "..."}}   # poll GET /v1/async/scrape/<request_id>
```

Dedicated scrapers (`target` and `serp` kinds) post to `/v1/scrape/<endpoint>` (`amazon/product`, `google/search`, ...) with `{"query": "<ASIN or keywords>", "output": ["json"], "domain": "de", ...}`, or a product URL to the endpoint's target (`/v1/scrape/amazon` with `{"url": ...}`), never both. The parsed JSON is in `results[0].json`, mapped to the canonical schema by `map.py`. `OPTIONS /v1/scrape/<endpoint>` lists an endpoint's parameters.

## Production patterns

| Pattern | When | How |
|---|---|---|
| Sync | modest volume, simple ops | `POST webapi.oxylabs.io/v1/scrape`; semaphore, jittered backoff, poll a 202, stop on quota or auth |
| Async | larger runs, long `run_js` pages | `POST /v1/async/scrape` returns 202 with `metadata.request_id`; poll `GET /v1/async/scrape/<id>` until `state` is `done` (a 404 means the job expired: submit again); persist request ids so a restart resumes |
| Batch | many URLs at once | `POST /v1/async/scrape/batch` (or `/v1/async/scrape/batch/<endpoint>`) with `url` or `query` as a list of up to 5,000; the other fields apply to every item; same polling |
| Callback and cloud storage | their infra has a webhook and a bucket | async only: `callback_url` on the job; `storage: {"type": "s3", "url": ...}` (also `s3_gzip`, `s3_compatible`, `gcs`, `tos`) so results land in their bucket; the callback triggers parsing |
| Dedicated scrapers | supported marketplaces and SERPs | `/v1/scrape/<endpoint>` with `output: ["json"]`; nothing to maintain except `map.py` |

Check the current Web API docs for limits before relying on the async patterns: https://developers.oxylabs.io/products/web-api/scrape/delivery-modes

## Runbook contents (write it into the repo)

- configuration: which env vars or secret-store keys, and the fetch profile;
- how to run, schedule and stop; resume behaviour;
- failure handling: what the failure records mean, retry and reparse;
- drift check: re-run `lab.evaluate --cmd` on the fixtures, and `/gather:drift` for fresh samples;
- size of a run: URLs, requests, time and disk, from `mcp__plugin_gather_lab__estimate`.

The user deploys; the plugin never deploys or schedules anything.
