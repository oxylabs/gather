"""Oxylabs Web API client: POST /v1/scrape (generic) and /v1/scrape/{target}[/{collection}] (dedicated parsers),
with 202 polling via GET /v1/async/scrape/{id}."""
from __future__ import annotations

import asyncio
import base64
import difflib
import gzip
import logging
import os
import random
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from dsb import __version__
from dsb.creds import WebApiCreds, key_setup
from dsb.geo import geo_for_url, is_amazon, normalize_geo

DEFAULT_BASE_URL = "https://webapi.oxylabs.io"
POOL_CONNECTIONS = 16  # connections per httpx pool (WebApiClient._client)
RETRYABLE_HTTP = (408, 429, 500, 502, 503, 504)  # plus any response whose state is "faulted" (not charged)
QUOTA_WINDOW_S = 30  # docs: a 429 that persists through more than 30 s of backoff is quota exhaustion
POLL_S = 5  # seconds between GET /v1/async/scrape/{id} polls; tests set 0
BACKOFF_BASE = 1.0  # seconds; tests set 0
BACKOFF_MAX = 8.0
# Usage metrics. Which header the Web API records is not confirmed yet (2026-11-13): both carry the same tag.
ATTRIBUTION_HEADERS = ("User-Agent", "X-Oxylabs-Client")
CLIENT_NAME = "oxylabs-dataset-builder"

logger = logging.getLogger(__name__)
# Free endpoint discovery, cached per process as the docs ask: base URL -> sync endpoints; (base URL, endpoint) -> spec
# endpoint discovery caches, {key: (fetched_at, value)}: Oxylabs adds scrapers and changes parameters over time
_SCRAPERS: dict[str, tuple[float, list[str]]] = {}
_OPTIONS: dict[tuple[str, str], tuple[float, dict]] = {}
DISCOVERY_TTL_S = 3600


def client_tag(env=None) -> str:
    """oxylabs-dataset-builder/<version>, plus the agent host (DSB_HOST from the MCP config) when it is set."""
    host = ((os.environ if env is None else env).get("DSB_HOST") or "").strip()
    return f"{CLIENT_NAME}/{__version__}" + (f" ({host})" if host else "")


def client_headers(env=None) -> dict[str, str]:
    tag = client_tag(env)
    return {h: tag for h in ATTRIBUTION_HEADERS}


@dataclass
class FetchResult:
    status: str  # ok | failed | timeout | not_found | blocked | quota | auth | rate_limited
    status_code: int | None = None  # the target site's status (results[0].metadata.statuses.http_request.code)
    html: str | None = None
    png: bytes | None = None
    parsed: dict | list | None = None
    final_url: str | None = None
    job_id: str | None = None
    error: str | None = None
    seconds: float | None = None  # time the Web API took, retries included (not the wait for a free request slot)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class _Retry(Exception):
    def __init__(self, result: FetchResult):
        self.result = result


def binary_url(url: str) -> bool:
    """A compressed file (sitemap.xml.gz): the Web API has no binary output, so it may come back unreadable."""
    return urlparse(url).path.lower().endswith((".gz", ".gzip"))


def decode_binary(content: str) -> str:
    """A base64 result as text, gunzipped when it is gzip. Content that is not base64 is returned as it is."""
    try:
        data = base64.b64decode(content, validate=True)
    except ValueError:
        return content
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError):
            return content
    return data.decode("utf-8", "replace")


def _result_status(code: int | None) -> str:
    if code is None or 200 <= code < 300:
        return "ok"
    if code in (404, 410):
        return "not_found"
    if code in (401, 403, 407, 451):
        return "blocked"
    return "failed"  # other target 4xx/5xx


def _json(resp: httpx.Response):
    try:
        return resp.json()
    except ValueError:
        return None


def _state(data) -> str | None:
    # The docs show both keys: sync responses "state", async single jobs "status".
    return (data.get("state") or data.get("status")) if isinstance(data, dict) else None


def _http_error(code: int, problem, path: str) -> FetchResult:
    """An RFC 9457 problem body: branch on its title, never on its detail prose."""
    p = problem if isinstance(problem, dict) else {}
    title = str(p.get("title") or "")
    if code == 401:  # empty body
        return FetchResult("auth", error=f"Web API rejected the key (HTTP 401). {key_setup()}")
    if code == 403:
        return FetchResult("auth", error=f"Web API HTTP 403 {title}: this Web API instance is not entitled to {path}")
    if code == 429:
        if "QUOTA" in title.upper():
            return FetchResult("quota", error=f"Web API HTTP 429 {title}: the account's credit is used up")
        return FetchResult("rate_limited", error="Web API HTTP 429 after retries: rate limited; lower max_concurrency "
                                                 "and resume")
    errs = "; ".join(f"{e.get('pointer')} {e.get('detail') or ''}".strip() for e in p.get("errors") or []
                     if isinstance(e, dict) and e.get("pointer"))
    return FetchResult("failed", error=f"Web API HTTP {code} {title}".rstrip() + (f": {errs}"[:500] if errs else ""))


class WebApiClient:
    def __init__(self, creds: WebApiCreds, base_url: str | None = None, concurrency: int = 8, timeout: float = 180,
                 retries: int = 3):
        """retries = total attempts. timeout also bounds polling."""
        self.creds = creds
        self.base_url = (base_url or os.environ.get("OXYLABS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.concurrency = max(1, int(concurrency))
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop = None
        self._http: list[httpx.AsyncClient] = []
        self._http_loop = None
        self._http_next = 0
        self._first_429: float | None = None  # client-wide: start of an unbroken run of 429s

    def _auth(self) -> dict:
        return {"headers": {"Authorization": f"Bearer {self.creds.api_key}", **client_headers()}}

    def _client(self) -> httpx.AsyncClient:
        """Kept-alive connection pools per event loop: a client per request paid a TLS handshake and about 4 ms of
        event loop time for every page. Pools of at most POOL_CONNECTIONS, used in turn: httpcore scans every
        connection of a pool on each request event, which made 140 connections in one pool slower than 70.
        shortcut: clients of a finished loop are left to the garbage collector; add an explicit close when a
        long-lived owner appears."""
        loop = asyncio.get_running_loop()
        if not self._http or self._http_loop is not loop:
            n = -(-self.concurrency // POOL_CONNECTIONS)
            size = -(-self.concurrency // n)
            self._http = [httpx.AsyncClient(timeout=self.timeout, limits=httpx.Limits(
                max_connections=size, max_keepalive_connections=size), **self._auth()) for _ in range(n)]
            self._http_loop = loop
        self._http_next = (self._http_next + 1) % len(self._http)
        return self._http[self._http_next]

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:
            self._sem, self._sem_loop = asyncio.Semaphore(self.concurrency), loop
        return self._sem

    @staticmethod
    def build_request(url, *, render=None, png=False, geo_location=None, user_agent_type=None, endpoint=None,
                      extra=None) -> tuple[dict, str]:
        """(payload, path). Profile names in, Web API names out: run_js, output, location, device.
        endpoint=None is the generic /v1/scrape; "amazon/product" is a dedicated target, which a query posts to
        /v1/scrape/amazon/product and a URL to /v1/scrape/amazon (the target picks the parser from the URL)."""
        web = url.startswith(("http://", "https://"))
        if endpoint is None:
            url = url if web else "https://" + url  # probe: http:// to an https site comes back faulted
            payload: dict = {"url": url, "output": ["html", "screenshot"] if png else ["html"]}
            geo = normalize_geo(geo_location) if geo_location else geo_for_url(url)
            if geo and not is_amazon(url):
                payload["location"] = geo
            path = "/v1/scrape"
        else:
            payload = {"url": url} if web else {"query": url}
            payload["output"] = ["json"]
            if geo_location:  # amazon* take a postal code, every other target an ISO-2 country
                payload["location"] = geo_location if endpoint.startswith("amazon") else normalize_geo(geo_location)
            path = "/v1/scrape/" + (endpoint.split("/")[0] if web else endpoint)
        payload["run_js"] = bool(render or png)  # always explicit: an omitted run_js lets the API pick
        if user_agent_type:
            payload["device"] = user_agent_type
        if int((extra or {}).get("pages") or 1) > 1:
            # N results come back for 1 request: _parse keeps the first.
            raise ValueError("pages > 1 is not supported; request each page with start_page")
        payload.update(extra or {})
        return payload, path

    @staticmethod
    def _parse(data: dict) -> FetchResult:
        job_id = (data.get("metadata") or {}).get("request_id")
        res = FetchResult("ok", job_id=str(job_id) if job_id else None)
        results = data.get("results") or []
        r = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else None
        if r is None:
            return FetchResult("failed", error="Web API returned no results", job_id=res.job_id)
        meta = r.get("metadata") or {}
        code = ((meta.get("statuses") or {}).get("http_request") or {}).get("code")
        res.status_code = code if isinstance(code, int) else None
        res.final_url = meta.get("url")
        res.html = r.get("html") if isinstance(r.get("html"), str) else None
        res.parsed = r.get("json") if isinstance(r.get("json"), (dict, list)) else None
        if isinstance(shot := r.get("screenshot"), str) and shot:
            try:
                res.png = base64.b64decode(shot)
            except ValueError:
                logger.warning("undecodable screenshot for job %s", res.job_id)
        res.status = _result_status(res.status_code)
        if res.status != "ok":
            res.error = f"target returned HTTP {res.status_code}"
        elif not (res.html or res.png or res.parsed):
            res.status, res.error = "failed", "empty content"
        return res

    @staticmethod
    async def _send(request) -> httpx.Response:
        try:
            return await request
        except httpx.TimeoutException:
            raise _Retry(FetchResult("timeout", error="Web API request timed out"))
        except httpx.TransportError as e:
            raise _Retry(FetchResult("failed", error=f"transport error: {e.__class__.__name__}: {e}"))

    def _check(self, resp: httpx.Response, path: str) -> dict | FetchResult:
        """The body of a usable response, or the final error. Raises _Retry for a retryable one."""
        code, data = resp.status_code, _json(resp)
        if code == 429:
            err = _http_error(code, data, path)
            if err.status == "quota":
                return err
            now = time.monotonic()
            if self._first_429 is None:
                self._first_429 = now
            elif now - self._first_429 > QUOTA_WINDOW_S:
                return FetchResult("quota", error=f"Web API answered 429 for over {QUOTA_WINDOW_S} s: quota used up or "
                                                  "too much concurrency; lower max_concurrency and resume")
            raise _Retry(err)
        self._first_429 = None
        if _state(data) == "faulted":
            raise _Retry(FetchResult("failed", error="Web API request faulted after its own retries (not charged)"))
        if code in RETRYABLE_HTTP:
            raise _Retry(_http_error(code, data, path))
        if code >= 300:
            return _http_error(code, data, path)
        if not isinstance(data, dict):
            return FetchResult("failed", error="Web API returned invalid JSON")
        return data

    async def _poll(self, http: httpx.AsyncClient, path: str, data: dict, deadline: float) -> dict | FetchResult | None:
        """GET the async job until it is no longer pending. None when it expired (HTTP 404)."""
        job = (data.get("metadata") or {}).get("request_id")
        if not job:
            return FetchResult("failed", error="Web API answered pending without a request_id")
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return FetchResult("timeout", error=f"Web API job still pending after {self.timeout:g} s",
                                   job_id=str(job))
            await asyncio.sleep(min(POLL_S, left))
            try:
                resp = await http.get(f"{self.base_url}/v1/async/scrape/{job}", timeout=max(left, 1))
            except httpx.TransportError:  # the job keeps running: poll again rather than pay for a resubmit
                continue
            if resp.status_code == 404:
                return None
            if resp.status_code in RETRYABLE_HTTP and _state(_json(resp)) != "faulted":
                continue
            data = self._check(resp, path)
            if isinstance(data, FetchResult) or _state(data) != "pending":
                return data

    async def _free(self, method: str, path: str):
        """A free (unbilled) discovery call; ValueError with the API's error for a non-2xx answer."""
        resp = await self._client().request(method, self.base_url + path)
        if resp.status_code >= 300:
            raise ValueError(_http_error(resp.status_code, _json(resp), path).error)
        return _json(resp)

    async def scrapers(self) -> list[str]:
        """The sync dedicated-scraper endpoints from GET /v1/scrapers (free), e.g. amazon/product. Cached an hour."""
        hit = _SCRAPERS.get(self.base_url)
        if hit is None or time.monotonic() - hit[0] > DISCOVERY_TTL_S:
            names = (await self._free("GET", "/v1/scrapers") or {}).get("scrapers")
            if not isinstance(names, list):
                raise ValueError("GET /v1/scrapers returned no list")
            hit = _SCRAPERS[self.base_url] = (time.monotonic(), sorted(
                n.removeprefix("/v1/scrape/") for n in names if isinstance(n, str) and n.startswith("/v1/scrape/")))
        return hit[1]

    async def endpoint_params(self, endpoint: str) -> dict:
        """OPTIONS /v1/scrape/<endpoint> (free): each parameter's type, required flag, enum, default. Cached an hour."""
        hit = _OPTIONS.get((self.base_url, endpoint))
        if hit is None or time.monotonic() - hit[0] > DISCOVERY_TTL_S:
            spec = await self._free("OPTIONS", "/v1/scrape/" + endpoint)
            hit = _OPTIONS[(self.base_url, endpoint)] = (time.monotonic(), spec if isinstance(spec, dict) else {})
        return hit[1]

    async def check_params(self, endpoint: str, params: dict | None) -> str | None:
        """Parameter names the endpoint does not take (any more), found from OPTIONS before anything is spent.
        None when they are all listed, or when the spec can't be read (the request will say why)."""
        if not params:
            return None
        try:
            spec = await self.endpoint_params(endpoint)
        except (httpx.HTTPError, ValueError):
            return None
        unknown = sorted(set(params) - set(spec) - {"query", "url"}) if spec else []
        return f"{endpoint} does not take {', '.join(unknown)}; it takes {', '.join(sorted(spec))}" if unknown \
            else None

    async def check_endpoint(self, endpoint: str, query: str = "") -> str | None:
        """Why a dedicated-scraper request would fail before it reached a parser, found before anything is spent:
        an endpoint GET /v1/scrapers does not list, or a URL for an endpoint whose target has no URL route
        (/v1/scrape/<target>). None when it is fine, or when the list can't be read (the request will say why)."""
        try:
            names = await self.scrapers()
        except (httpx.HTTPError, ValueError):
            return None
        if endpoint not in names:
            close = difflib.get_close_matches(endpoint, names, n=5, cutoff=0.5)
            return f"unknown Web API endpoint {endpoint!r}" + (
                f"; similar endpoints: {', '.join(close)}" if close else "; net.scrapers lists them")
        target = endpoint.split("/")[0]
        if query.startswith(("http://", "https://")) and target not in names:
            return (f"{endpoint} takes an ID or keyword as query, not a URL: the Web API has no /v1/scrape/{target} "
                    "route for URLs")
        return None

    async def _similar(self, path: str) -> str:
        """Endpoints named like an unknown target, from GET /v1/scrapers."""
        try:
            sync = await self.scrapers()
        except (httpx.HTTPError, ValueError):
            return ""
        close = difflib.get_close_matches(path.removeprefix("/v1/scrape/"), sync, n=5, cutoff=0.5)
        return f"; similar endpoints: {', '.join(close)}" if close else "; GET /v1/scrapers lists the endpoints"

    async def _attempt(self, http: httpx.AsyncClient, path: str, payload: dict) -> FetchResult:
        deadline = time.monotonic() + self.timeout
        for _ in range(2):  # a poll 404 means the async job expired: submit it once more
            resp = await self._send(http.post(self.base_url + path, json=payload))
            data = self._check(resp, path)
            if isinstance(data, FetchResult):
                if resp.status_code == 404 and path != "/v1/scrape":
                    data.error += await self._similar(path)
                return data
            if resp.status_code == 202 or _state(data) == "pending":
                data = await self._poll(http, path, data, deadline)
                if data is None:
                    continue
                if isinstance(data, FetchResult):
                    return data
            return self._parse(data)
        return FetchResult("failed", error="Web API async job expired twice")

    async def fetch(self, url: str, *, render=None, png=False, geo_location=None, user_agent_type=None,
                    endpoint=None, extra=None) -> FetchResult:
        payload, path = self.build_request(url, render=render, png=png, geo_location=geo_location,
                                           user_agent_type=user_agent_type, endpoint=endpoint, extra=extra)
        async with self._semaphore():
            started = time.monotonic()
            http = self._client()
            for attempt in range(self.retries):
                try:
                    result = await self._attempt(http, path, payload)
                    break
                except _Retry as r:
                    result = r.result
                    if attempt + 1 < self.retries:
                        delay = min(BACKOFF_MAX, BACKOFF_BASE * 2 ** attempt)
                        await asyncio.sleep(random.uniform(delay / 2, delay))  # jitter
            result.seconds = round(time.monotonic() - started, 3)
        if endpoint is None and result.ok and result.html and binary_url(url):
            result.html = decode_binary(result.html)
            if not result.html.lstrip().startswith("<"):
                result.status, result.error = "failed", (
                    "the Web API returned this compressed file as unreadable text (it has no binary output); "
                    "use an uncompressed sitemap listed in robots.txt or a sitemap index")
        return result
