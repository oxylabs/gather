# Storage module

`storage.py` is one module for every backend. Copy it from `${CLAUDE_PLUGIN_ROOT}/templates/crawler/storage.py` as-is; never modify or rewrite it.

## Streaming sink (how main.py must use it)

```python
from storage import emit, finalize

for url in found_urls:
    if not emit(url):   # False once URL_LIMIT is reached: stop crawling
        break
...
urls = finalize(storage_type=args.storage_type)   # the only output step
```

- `emit(url)` appends `{"url": ...}` to `$OUTPUT_DIR/discovered.jsonl` immediately, deduplicated and capped at `URL_LIMIT`. A restarted crawl keeps what was already found, so discovery is resumable.
- `finalize(storage_type)` closes the stream, writes `_manifest.json` and stores the full list with the chosen backend (`discovered_urls.json` locally).
- `drop(url)` counts a URL the crawl saw and deliberately left out (not a target), in `dropped.jsonl` and `_manifest.json` `dropped_urls`. The run compares discovered + dropped with the site's own item total.
- `chain_end(entry, reason, pages, last_url=None, *, next_url=None, pager_last=None)` logs why one listing chain stopped (a category's pages, a query, an API sweep) in `chains.jsonl`. `reason` is `no_next`, `repeat` (the page added no new item), `empty`, `error` (the page failed twice) or `limit` (`--max-pages`/`--max-urls`); anything else raises `ValueError`. `pager_last` is the highest page number the chain's pager showed. The run report lists the chains by reason and warns about chains that ended on an error or before `pager_last`.
- The Gather runner reads `discovered.jsonl` while the crawler is still running, so URLs must be emitted as they are found, not collected and saved at the end.

## Gather crawl tests vs runs

| Mode | `--storage-type` | Set by the engine | Credentials |
|---|---|---|---|
| `net.crawl_test` | `local` | `OUTPUT_DIR`, `URL_LIMIT` | `OXYLABS_WEB_API_KEY` injected into that subprocess only |
| `net.run` discovery | `local` | `OUTPUT_DIR`, `URL_LIMIT` | same |

Never ask the user for a bucket or region for these. Never invent `AWS_BUCKET_NAME`.

## Standalone use (exported project, Docker)

| Backend | Required env vars | Optional env vars |
|---|---|---|
| `local` | none | `OUTPUT_DIR` (default `output`), `URL_LIMIT` |
| `s3` | `S3_BUCKET` | `S3_PREFIX` (enables the chunked sink), `CHUNK_SIZE` (default 5000), `URL_LIMIT`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_DEFAULT_REGION`, `S3_KEY` |
| `kafka` | none (defaults) | `KAFKA_BOOTSTRAP_SERVERS` (default `localhost:9092`), `KAFKA_TOPIC` (default `crawled-urls`), `KAFKA_SECURITY_PROTOCOL`, `KAFKA_SASL_MECHANISM`, `KAFKA_SASL_USERNAME`, `KAFKA_SASL_PASSWORD` |

With `S3_PREFIX` set, S3 mode writes chunk files `<prefix>chunk-00000.jsonl` (one URL per line) and `<prefix>_manifest.json`. The `boto3` and `confluent-kafka` lines in `requirements.txt` are commented out; uncomment them only for S3 or Kafka use.

```bash
docker run crawler --max-pages 5                                                     # local
docker run -e S3_BUCKET=my-bucket -e AWS_DEFAULT_REGION=eu-west-1 crawler --storage-type s3
docker run -e KAFKA_BOOTSTRAP_SERVERS=broker:9092 -e KAFKA_TOPIC=urls crawler --storage-type kafka
```

**Anti-patterns:**
- reading `AWS_BUCKET_NAME` or `AWS_REGION` instead of `S3_BUCKET` / `AWS_DEFAULT_REGION`;
- rewriting `storage.py`;
- hardcoding a bucket or region in Python;
- writing URL files directly from `main.py`.

If the user wants S3 or Kafka for standalone Docker use, document only the environment variables above (in the export README); never hardcode connection details.
