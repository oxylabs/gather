"""
Unified storage module. Supports local, S3, and Kafka backends.

Copy this file as-is into every generated crawler; do NOT modify it.

Crawlers stream every discovered URL through emit(url): it appends
{"url": ...} lines to $OUTPUT_DIR/discovered.jsonl (deduplicated, capped
at URL_LIMIT, resumable across restarts). At the end, finalize(storage_type)
writes discovered_urls.json plus _manifest.json locally, or hands the URLs to
the S3/Kafka backend.

Two more records let the run tell a finished crawl from one that stopped early:
drop(url) counts a URL the crawl saw and deliberately left out (an accessory in a
shoe category), and chain_end(...) logs why each listing chain (a category's
pages, an API sweep) stopped, in $OUTPUT_DIR/chains.jsonl.

For S3 runs with S3_PREFIX set, ChunkedUrlSink streams chunked JSONL to S3.
"""

import json
import os
from typing import Iterator

STORAGE_VERSION = 4  # bump when the sink contracts change


def save_urls(urls: list[str], storage_type: str = "local") -> None:
    """Save URLs using the specified storage backend.

    Args:
        urls: List of URLs to save.
        storage_type: One of 'local', 's3', 'kafka'.
    """
    if storage_type == "s3":
        prefix = os.environ.get("S3_PREFIX")
        if prefix:
            sink = ChunkedUrlSink.from_env()
            for url in urls:
                sink.add(url)
            sink.close()
        else:
            _save_to_s3(urls)
    elif storage_type == "kafka":
        _save_to_kafka(urls)
    else:
        _save_to_local(urls)


class ChunkedUrlSink:
    """Incremental URL sink — flushes deduplicated URLs to S3 as chunked JSONL."""

    def __init__(
        self,
        *,
        bucket: str,
        prefix: str,
        chunk_size: int = 5000,
        url_limit: int | None = None,
    ) -> None:
        self._bucket = bucket
        self._prefix = prefix.rstrip("/") + "/"
        self._chunk_size = max(1, chunk_size)
        self._url_limit = url_limit
        self._seen: set[str] = set()
        self._buffer: list[str] = []
        self._chunk_seq = 0
        self._total = 0
        self._stopped = False
        self._chunks: list[dict] = []

    @classmethod
    def from_env(cls) -> "ChunkedUrlSink":
        bucket = os.environ.get("S3_BUCKET")
        if not bucket:
            raise ValueError("S3_BUCKET environment variable required")
        prefix = os.environ.get("S3_PREFIX", "")
        if not prefix:
            raise ValueError("S3_PREFIX environment variable required for chunked sink")
        chunk_size = int(os.environ.get("CHUNK_SIZE", "5000"))
        limit_raw = os.environ.get("URL_LIMIT")
        url_limit = int(limit_raw) if limit_raw else None
        return cls(
            bucket=bucket,
            prefix=prefix,
            chunk_size=chunk_size,
            url_limit=url_limit,
        )

    @property
    def total(self) -> int:
        return self._total

    @property
    def stopped(self) -> bool:
        return self._stopped

    def add(self, url: str) -> bool:
        """Add a URL. Returns False if limit reached and URL was not stored."""
        if self._stopped:
            return False
        if url in self._seen:
            return True
        if self._url_limit is not None and self._total >= self._url_limit:
            self._stopped = True
            return False
        self._seen.add(url)
        self._buffer.append(url)
        self._total += 1
        if len(self._buffer) >= self._chunk_size:
            self.flush()
        if self._url_limit is not None and self._total >= self._url_limit:
            self._stopped = True
        return True

    def add_many(self, urls: Iterator[str]) -> int:
        added = 0
        for url in urls:
            if not self.add(url):
                break
            added += 1
        return added

    def flush(self) -> None:
        if not self._buffer:
            return
        key = f"{self._prefix}chunk-{self._chunk_seq:05d}.jsonl"
        body = "\n".join(self._buffer) + "\n"
        _s3_put_bytes(self._bucket, key, body.encode("utf-8"), "application/x-ndjson")
        self._chunks.append({"key": key, "count": len(self._buffer), "seq": self._chunk_seq})
        print(json.dumps({
            "type": "chunk_flushed",
            "seq": self._chunk_seq,
            "count": len(self._buffer),
            "total": self._total,
            "key": key,
        }))
        self._buffer = []
        self._chunk_seq += 1
        self._write_manifest()

    def close(self) -> None:
        self.flush()
        self._write_manifest(final=True)
        print(json.dumps({"type": "sink_closed", "total": self._total, "chunks": len(self._chunks)}))

    def _write_manifest(self, final: bool = False) -> None:
        manifest = {
            "version": STORAGE_VERSION,
            "total_urls": self._total,
            "chunk_size": self._chunk_size,
            "url_limit": self._url_limit,
            "final": final,
            "chunks": list(self._chunks),
        }
        key = f"{self._prefix}_manifest.json"
        _s3_put_bytes(
            self._bucket,
            key,
            json.dumps(manifest, indent=2).encode("utf-8"),
            "application/json",
        )


class LocalUrlSink:
    """Streaming local URL sink: one JSON line per new URL, flushed as it is found."""

    FILENAME = "discovered.jsonl"
    DROPPED = "dropped.jsonl"
    CHAINS = "chains.jsonl"

    def __init__(self, output_dir: str, url_limit: int | None = None) -> None:
        self._dir = output_dir
        self._url_limit = url_limit
        self._stopped = False
        os.makedirs(output_dir, exist_ok=True)
        self.path = os.path.join(output_dir, self.FILENAME)
        self._order, self._file = self._open(self.path)  # resume: keep what an earlier run already found
        self._seen: set[str] = set(self._order)
        self._dropped: set[str] | None = None  # dropped.jsonl, opened by the first drop()
        if self._url_limit is not None and len(self._order) >= self._url_limit:
            self._stopped = True

    @staticmethod
    def _open(path: str):
        """The URLs a file already holds (in order, deduplicated) and the file opened for appending."""
        order, seen, line = [], set(), "\n"
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        url = json.loads(line)["url"]
                    except (ValueError, KeyError, TypeError):
                        continue  # a torn last line from a killed run
                    if url not in seen:
                        seen.add(url)
                        order.append(url)
        fh = open(path, "a", encoding="utf-8", buffering=1)
        if not line.endswith("\n"):  # a killed run left no final newline: the next URL must not join that line
            fh.write("\n")
        return order, fh

    @classmethod
    def from_env(cls) -> "LocalUrlSink":
        limit_raw = os.environ.get("URL_LIMIT")
        return cls(os.environ.get("OUTPUT_DIR", "output"), int(limit_raw) if limit_raw else None)

    @property
    def total(self) -> int:
        return len(self._order)

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def urls(self) -> list[str]:
        return list(self._order)

    def add(self, url: str) -> bool:
        """Add a URL. Returns False once the limit is reached and the URL was not stored."""
        if self._stopped:
            return False
        if url in self._seen:
            return True
        self._seen.add(url)
        self._order.append(url)
        self._file.write(json.dumps({"url": url}) + "\n")
        if self._url_limit is not None and len(self._order) >= self._url_limit:
            self._stopped = True
        return True

    def drop(self, url: str) -> None:
        if self._dropped is None:
            order, self._dropped_file = self._open(os.path.join(self._dir, self.DROPPED))
            self._dropped = set(order)
        if url not in self._dropped and url not in self._seen:
            self._dropped.add(url)
            self._dropped_file.write(json.dumps({"url": url}) + "\n")

    def chain_end(self, record: dict) -> None:
        with open(os.path.join(self._dir, self.CHAINS), "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def close(self) -> None:
        if not self._file.closed:
            self._file.close()
        if self._dropped is not None and not self._dropped_file.closed:
            self._dropped_file.close()
        manifest = {
            "version": STORAGE_VERSION,
            "total_urls": self.total,
            "dropped_urls": len(self._dropped or ()),
            "url_limit": self._url_limit,
            "limit_reached": self._stopped,
            "final": True,
            "file": self.FILENAME,
        }
        with open(os.path.join(self._dir, "_manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)


_sink: LocalUrlSink | None = None


def _local_sink() -> LocalUrlSink:
    global _sink
    if _sink is None:
        _sink = LocalUrlSink.from_env()
    return _sink


def emit(url: str) -> bool:
    """Stream one discovered URL to $OUTPUT_DIR/discovered.jsonl.

    Returns False once URL_LIMIT is reached: stop crawling then.
    """
    return _local_sink().add(url)


def drop(url: str) -> None:
    """Count a URL the crawl saw and deliberately left out (not a target: an accessory in a
    shoe category). The run compares discovered + dropped with the site's own item total."""
    _local_sink().drop(url)


CHAIN_REASONS = ("no_next", "repeat", "empty", "error", "limit")


def chain_end(entry: str, reason: str, pages: int, last_url: str | None = None, *,
              next_url: str | None = None, pager_last: int | None = None) -> None:
    """Log why one listing chain stopped (a category's pages, a query, an API sweep).

    entry: the chain's first URL. reason: no_next (the last page links no next page),
    repeat (the page added no new item), empty (no items), error (the page failed
    twice), limit (--max-pages/--max-urls). pages: listing pages the chain read.
    pager_last: the highest page number the chain's pager showed, when the site shows one.
    """
    if reason not in CHAIN_REASONS:
        raise ValueError(f"chain_end reason must be one of {CHAIN_REASONS}, not {reason!r}")
    _local_sink().chain_end({"entry": entry, "reason": reason, "pages": pages, "last_url": last_url,
                             "next_url": next_url, "pager_last": pager_last})


def limit_reached() -> bool:
    return _sink is not None and _sink.stopped


def finalize(storage_type: str = "local") -> list[str]:
    """Close the stream and store the full URL list with the chosen backend."""
    sink = _local_sink()
    sink.close()
    urls = sink.urls
    save_urls(urls, storage_type=storage_type)
    return urls


def _save_to_local(urls: list[str]) -> None:
    output_dir = os.environ.get("OUTPUT_DIR", "output")
    os.makedirs(output_dir, exist_ok=True)
    filepath = os.path.join(output_dir, "discovered_urls.json")
    with open(filepath, "w") as f:
        json.dump(urls, f, indent=2)
    print(f"Saved {len(urls)} URLs to {filepath}")


def _s3_client():
    import boto3

    region = os.environ.get("AWS_DEFAULT_REGION")
    client_kwargs = {}
    if region:
        client_kwargs["region_name"] = region
    access_key = os.environ.get("AWS_ACCESS_KEY_ID")
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
    if access_key and secret_key:
        client_kwargs["aws_access_key_id"] = access_key
        client_kwargs["aws_secret_access_key"] = secret_key
    return boto3.client("s3", **client_kwargs)


def _s3_put_bytes(bucket: str, key: str, body: bytes, content_type: str) -> None:
    s3 = _s3_client()
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
    print(f"Uploaded s3://{bucket}/{key} ({len(body)} bytes)")


def _save_to_s3(urls: list[str]) -> None:
    bucket = os.environ.get("S3_BUCKET")
    if not bucket:
        raise ValueError("S3_BUCKET environment variable required")
    key = os.environ.get("S3_KEY", "discovered_urls.json")
    _s3_put_bytes(
        bucket,
        key,
        json.dumps(urls, indent=2).encode("utf-8"),
        "application/json",
    )
    print(f"Uploaded {len(urls)} URLs to s3://{bucket}/{key}")


def _save_to_kafka(urls: list[str]) -> None:
    from confluent_kafka import Producer

    topic = os.environ.get("KAFKA_TOPIC", "crawled-urls")
    servers = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
    protocol = os.environ.get("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT")

    conf = {
        "bootstrap.servers": servers,
        "security.protocol": protocol,
    }
    if protocol in ("SASL_PLAINTEXT", "SASL_SSL"):
        conf["sasl.mechanism"] = os.environ.get("KAFKA_SASL_MECHANISM", "PLAIN")
        conf["sasl.username"] = os.environ.get("KAFKA_SASL_USERNAME", "")
        conf["sasl.password"] = os.environ.get("KAFKA_SASL_PASSWORD", "")

    producer = Producer(conf)
    for url in urls:
        producer.produce(topic, value=json.dumps({"url": url}).encode("utf-8"))
    producer.flush()
    print(f"Published {len(urls)} URLs to Kafka topic '{topic}'")
