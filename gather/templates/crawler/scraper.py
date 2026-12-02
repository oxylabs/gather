"""Oxylabs Web API async scraper.

Copy this file as-is into every generated crawler's crawler/ directory.
Do NOT modify: this is the standard interface for fetching pages.

Requires OXYLABS_WEB_API_KEY: a Web API instance key (sent as Bearer token).
Optional: OXYLABS_BASE_URL (default https://webapi.oxylabs.io).
Set by gather: DSB_WSA_USAGE_FILE (one JSON line appended per Web API request, for exact metering; a refused
call appends {"refused": true, "url": ...}) and DSB_WSA_MAX_REQUESTS (requests allowed in this process). Calls over
the cap fail with "request cap reached".
DSB_USER_AGENT: the tag sent with each Web API request (default CLIENT_TAG).
"""
import asyncio
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

WEB_API_BASE_URL = "https://webapi.oxylabs.io"
ATTRIBUTION_HEADERS = ("User-Agent", "X-Oxylabs-Client")  # Gather usage metrics
CLIENT_TAG = "oxylabs-dataset-builder (crawler)"
RETRYABLE_HTTP = (408, 429, 500, 502, 503, 504)  # plus any response whose state is "faulted" (not charged)
QUOTA_WINDOW_S = 30  # a 429 that persists through more than 30 s of backoff is quota exhaustion
POLL_S = 5  # seconds between polls of an async (HTTP 202) job
FETCH_KEYS = ("render", "png", "geo_location", "user_agent_type")  # the profile names a crawler may pass in params

TLD_TO_COUNTRY_ISO = {
    "ad": "AD", "ae": "AE", "al": "AL", "am": "AM", "as": "AS",
    "at": "AT", "az": "AZ", "ba": "BA", "be": "BE", "bf": "BF",
    "bg": "BG", "bi": "BI", "bj": "BJ", "bs": "BS", "by": "BY",
    "ca": "CA", "cd": "CD", "cf": "CF", "cg": "CG",
    "ch": "CH", "ci": "CI", "cl": "CL", "cm": "CM", "cn": "CN",
    "co.ao": "AO", "co.bw": "BW", "co.ck": "CK", "co.cr": "CR",
    "co.id": "ID", "co.il": "IL", "co.in": "IN", "co.jp": "JP",
    "co.ke": "KE", "co.kr": "KR", "co.ls": "LS", "co.ma": "MA",
    "co.mz": "MZ", "co.nz": "NZ", "co.th": "TH", "co.tz": "TZ",
    "co.ug": "UG", "co.uk": "GB", "co.uz": "UZ", "co.ve": "VE",
    "co.vi": "VI", "co.za": "ZA", "co.zm": "ZM", "co.zw": "ZW",
    "ao": "AO", "bw": "BW", "ck": "CK", "cr": "CR", "id": "ID",
    "il": "IL", "in": "IN", "jp": "JP", "ke": "KE", "kr": "KR",
    "ls": "LS", "ma": "MA", "mz": "MZ", "nz": "NZ", "th": "TH",
    "tz": "TZ", "ug": "UG", "uk": "GB", "uz": "UZ", "ve": "VE",
    "vi": "VI", "za": "ZA", "zm": "ZM", "zw": "ZW",
    "gov": "US", "us": "US", "gov.it": "IT", "com": "US",
    "com.af": "AF", "com.ag": "AG", "com.ai": "AI", "com.ar": "AR",
    "com.au": "AU", "com.bd": "BD", "com.bh": "BH", "com.bn": "BN",
    "com.bo": "BO", "com.br": "BR", "com.bz": "BZ", "com.co": "CO",
    "com.cu": "CU", "com.cy": "CY", "com.do": "DO", "com.ec": "EC",
    "com.eg": "EG", "com.et": "ET", "com.fj": "FJ", "com.gh": "GH",
    "com.gi": "GI", "com.gt": "GT", "com.hk": "HK", "com.jm": "JM",
    "com.kh": "KH", "com.kw": "KW", "com.lb": "LB", "com.ly": "LY",
    "com.mm": "MM", "com.mt": "MT", "com.mx": "MX", "com.my": "MY",
    "com.na": "NA", "com.nf": "NF", "com.ng": "NG", "com.ni": "NI",
    "com.np": "NP", "com.om": "OM", "com.pa": "PA", "com.pe": "PE",
    "com.ph": "PH", "com.pk": "PK", "com.pr": "PR", "com.py": "PY",
    "com.qa": "QA", "com.sa": "SA", "com.sb": "SB", "com.sg": "SG",
    "com.sl": "SL", "com.sv": "SV", "com.tj": "TJ", "com.tr": "TR",
    "com.tw": "TW", "com.ua": "UA", "com.uy": "UY", "com.vc": "VC",
    "com.vn": "VN",
    "af": "AF", "ag": "AG", "ar": "AR", "au": "AU",
    "bd": "BD", "bh": "BH", "bn": "BN", "bo": "BO", "br": "BR",
    "bz": "BZ", "cu": "CU", "cy": "CY", "do": "DO",
    "ec": "EC", "eg": "EG", "et": "ET", "fj": "FJ", "gh": "GH",
    "gi": "GI", "gt": "GT", "hk": "HK", "jm": "JM", "kh": "KH",
    "kw": "KW", "lb": "LB", "ly": "LY", "mm": "MM", "mt": "MT",
    "mx": "MX", "my": "MY", "na": "NA", "nf": "NF", "ng": "NG",
    "ni": "NI", "np": "NP", "om": "OM", "pa": "PA", "pe": "PE",
    "ph": "PH", "pk": "PK", "pr": "PR", "py": "PY", "qa": "QA",
    "sa": "SA", "sb": "SB", "sg": "SG", "sl": "SL", "sv": "SV",
    "tj": "TJ", "tr": "TR", "tw": "TW", "ua": "UA", "uy": "UY",
    "vc": "VC", "vn": "VN",
    "cv": "CV", "cz": "CZ", "de": "DE", "dj": "DJ", "dk": "DK",
    "dm": "DM", "dz": "DZ", "ee": "EE", "es": "ES", "fi": "FI",
    "fm": "FM", "fr": "FR", "ga": "GA", "ge": "GE", "gg": "GG",
    "gl": "GL", "gm": "GM", "gp": "GP", "gr": "GR", "gy": "GY",
    "hn": "HN", "hr": "HR", "ht": "HT", "hu": "HU", "ie": "IE",
    "im": "IM", "iq": "IQ", "is": "IS", "it": "IT", "je": "JE",
    "jo": "JO", "kg": "KG", "ki": "KI", "kz": "KZ", "la": "LA",
    "li": "LI", "lk": "LK", "lt": "LT", "lu": "LU", "lv": "LV",
    "md": "MD", "mg": "MG", "mk": "MK", "ml": "ML",
    "mn": "MN", "ms": "MS", "mu": "MU", "mv": "MV", "mw": "MW",
    "ne": "NE", "nl": "NL", "no": "NO", "nr": "NR", "nu": "NU",
    "pl": "PL", "pn": "PN", "ps": "PS", "pt": "PT", "ro": "RO",
    "rs": "RS", "ru": "RU", "rw": "RW", "sc": "SC", "se": "SE",
    "sh": "SH", "si": "SI", "sk": "SK", "sm": "SM", "sn": "SN",
    "so": "SO", "st": "ST", "td": "TD", "tg": "TG", "tk": "TK",
    "tl": "TL", "tm": "TM", "tn": "TN", "to": "TO", "tt": "TT",
    "vg": "VG", "vu": "VU", "ws": "WS",
}
# Country-code TLDs used as generic brands: geo-locating them picks the wrong country.
BRAND_TLDS = {
    "ai", "co", "me", "io", "tv", "fm", "ly", "to", "ws", "gg", "sh", "tk",
    "nu", "la", "cc", "so", "st", "vc", "ms", "im", "gl", "ag", "bz", "ac", "sc",
}


class PageStatus:
    OK = "OK"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    NOT_FOUND = "NOT_FOUND"


class PageResponse:
    def __init__(self, status: str = "FAILED", html_content: str = None, screenshot: str = None,
                 status_code: int = None, error: str = None, job_id: str = None):
        self.status = status
        self.html_content = html_content
        self.screenshot = screenshot  # base64 PNG, when params asked for png
        self.status_code = status_code  # target page status (or the Web API's HTTP status when the API failed)
        self.error = error
        self.job_id = job_id


def _is_amazon(url: str) -> bool:
    """Amazon hosts reject location on the generic /v1/scrape route."""
    host = urlparse(url if "://" in url else "https://" + url).hostname or ""
    return "amazon" in host.lower().rstrip(".").split(".")[:-1]


def geo_for_url(url: str) -> Optional[str]:
    """ISO-2 country for the URL's TLD; None for brand or unknown TLDs and Amazon hosts."""
    host = urlparse(url if "://" in url else "https://" + url).hostname or ""
    labels = host.lower().rstrip(".").split(".")
    if len(labels) < 2 or _is_amazon(url):
        return None
    if ".".join(labels[-2:]) in TLD_TO_COUNTRY_ISO:
        return TLD_TO_COUNTRY_ISO[".".join(labels[-2:])]
    if labels[-1] in BRAND_TLDS:
        return None
    return TLD_TO_COUNTRY_ISO.get(labels[-1])


def _auth_kwargs() -> dict:
    api_key = os.environ.get("OXYLABS_WEB_API_KEY")
    if not api_key:
        raise ValueError("OXYLABS_WEB_API_KEY environment variable required (an Oxylabs Web API key)")
    tag = os.environ.get("DSB_USER_AGENT") or CLIENT_TAG
    return {"headers": {"Authorization": f"Bearer {api_key}", **{h: tag for h in ATTRIBUTION_HEADERS}}}


_client: Optional[httpx.AsyncClient] = None
_client_loop = None


def _get_client() -> httpx.AsyncClient:
    """One pooled client per event loop (a client cannot outlive the loop it was made on)."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client_loop is not loop or _client.is_closed:
        _client = httpx.AsyncClient(limits=httpx.Limits(max_connections=None, max_keepalive_connections=100))
        _client_loop = loop
    return _client


def _build_payload(url: str, params: Optional[Dict[str, Any]]) -> dict:
    """The POST /v1/scrape body: render -> run_js (always explicit), png -> a screenshot output, geo_location (else
    the URL's TLD country, never for Amazon) -> location, user_agent_type -> device. Raises ValueError for any other
    key: dropping it silently would change what the crawler finds."""
    params = dict(params or {})
    bad = sorted(k for k in params if k not in FETCH_KEYS)
    if bad:
        raise ValueError(f"{', '.join(bad)}: not a Web API fetch parameter (use {', '.join(FETCH_KEYS)})")
    request_url = url if url.startswith(("http://", "https://")) else "https://" + url
    png = bool(params.get("png")) or params.get("render") == "png"
    payload = {"url": request_url, "output": ["html", "screenshot"] if png else ["html"]}
    geo = params.get("geo_location")
    if geo:  # the Web API answers 400 for anything but ISO-2: fail here, before a request is sent
        if not (isinstance(geo, str) and len(geo.strip()) == 2 and geo.strip().isalpha()):
            raise ValueError(f"geo_location {geo!r} must be an ISO-2 country code (e.g. DE)")
        geo = {"UK": "GB"}.get(geo.strip().upper(), geo.strip().upper())
    else:
        geo = geo_for_url(request_url)
    if geo and not _is_amazon(request_url):
        payload["location"] = geo
    payload["run_js"] = bool(params.get("render") or png)  # always explicit: an omitted run_js lets the API pick
    uat = params.get("user_agent_type")
    if uat:
        if uat not in ("desktop", "mobile"):
            raise ValueError(f"user_agent_type {uat!r} must be desktop or mobile")
        payload["device"] = uat
    return payload


class _Retry(Exception):
    def __init__(self, resp: PageResponse):
        super().__init__(resp.error)
        self.resp = resp


def _json(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        return None


def _state(data) -> Optional[str]:
    # Sync responses carry "state", async jobs "status".
    return (data.get("state") or data.get("status")) if isinstance(data, dict) else None


def _http_error(code: int, problem) -> PageResponse:
    """A Web API error from its RFC 9457 problem body (title and field pointers, not the detail prose)."""
    p = problem if isinstance(problem, dict) else {}
    if code == 401:
        logger.error("The Web API rejected the key (401); check OXYLABS_WEB_API_KEY")
    errs = "; ".join(f"{e.get('pointer')} {e.get('detail') or ''}".strip() for e in p.get("errors") or []
                     if isinstance(e, dict) and e.get("pointer"))
    error = f"Web API HTTP {code} {p.get('title') or ''}".rstrip() + (f": {errs}" if errs else "")
    return PageResponse(status=PageStatus.FAILED, status_code=code, error=error[:500])


_first_429: Optional[float] = None  # process-wide: start of an unbroken run of 429s


def _check(response: httpx.Response):
    """The body of a usable response, or the final error PageResponse. Raises _Retry for a retryable one."""
    global _first_429
    code, data = response.status_code, _json(response)
    if code == 429:
        err = _http_error(code, data)
        if isinstance(data, dict) and "QUOTA" in str(data.get("title") or "").upper():
            err.error += ": the account's credit is used up"
            return err
        now = time.monotonic()
        if _first_429 is None:
            _first_429 = now
        elif now - _first_429 > QUOTA_WINDOW_S:
            err.error += f" for over {QUOTA_WINDOW_S} s: quota used up or too much concurrency"
            return err
        raise _Retry(err)
    _first_429 = None
    if _state(data) == "faulted":
        raise _Retry(PageResponse(status=PageStatus.FAILED, status_code=code,
                                  error="Web API request faulted after its own retries (not charged)"))
    if code in RETRYABLE_HTTP:
        raise _Retry(_http_error(code, data))
    if code >= 300:
        return _http_error(code, data)
    if not isinstance(data, dict):
        return PageResponse(status=PageStatus.FAILED, error="invalid JSON from the Web API")
    return data


def _parse(data: dict) -> PageResponse:
    """Map a done Web API body to a PageResponse."""
    job_id = (data.get("metadata") or {}).get("request_id")
    job_id = str(job_id) if job_id else None
    results = data.get("results") or []
    r = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else None
    if r is None:
        return PageResponse(status=PageStatus.FAILED, error="no results", job_id=job_id)
    code = (((r.get("metadata") or {}).get("statuses") or {}).get("http_request") or {}).get("code")
    code = code if isinstance(code, int) else None
    html = r.get("html") if isinstance(r.get("html"), str) else None
    shot = r.get("screenshot") if isinstance(r.get("screenshot"), str) and r.get("screenshot") else None
    if code is None or 200 <= code < 300:
        status, error = (PageStatus.OK, None) if (html or shot) else (PageStatus.FAILED, "empty content")
    else:
        status = PageStatus.NOT_FOUND if code in (404, 410) else PageStatus.FAILED
        error = f"target status {code}"
    return PageResponse(status=status, html_content=html, screenshot=shot, status_code=code, error=error,
                        job_id=job_id)


async def _poll(client: httpx.AsyncClient, base: str, data: dict, auth: dict, deadline: float):
    """GET the async job until it is no longer pending. None when it expired (HTTP 404)."""
    job = (data.get("metadata") or {}).get("request_id")
    if not job:
        return PageResponse(status=PageStatus.FAILED, error="Web API answered pending without a request_id")
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return PageResponse(status=PageStatus.TIMEOUT, error="Web API job still pending at the timeout",
                                job_id=str(job))
        await asyncio.sleep(min(POLL_S, left))
        try:
            response = await client.get(f"{base}/v1/async/scrape/{job}", timeout=max(left, 1), **auth)
        except httpx.HTTPError:  # the job keeps running: poll again rather than pay for a resubmit
            continue
        if response.status_code == 404:
            return None
        if response.status_code in RETRYABLE_HTTP and _state(_json(response)) != "faulted":
            continue
        data = _check(response)
        if isinstance(data, PageResponse) or _state(data) != "pending":
            return data


async def _attempt(client: httpx.AsyncClient, base: str, payload: dict, auth: dict, timeout: int):
    """(PageResponse, target status code or None) of one attempt; raises _Retry for a retryable failure."""
    deadline = time.monotonic() + timeout
    for _ in range(2):  # a poll 404 means the async job expired: submit it once more
        try:
            response = await client.post(base + "/v1/scrape", json=payload, timeout=timeout, **auth)
        except httpx.TimeoutException:
            raise _Retry(PageResponse(status=PageStatus.TIMEOUT, error="timeout"))
        except httpx.HTTPError as e:
            raise _Retry(PageResponse(status=PageStatus.FAILED, error=f"transport error: {e}"))
        data = _check(response)
        if isinstance(data, PageResponse):
            return data, None
        if response.status_code == 202 or _state(data) == "pending":
            data = await _poll(client, base, data, auth, deadline)
            if data is None:
                continue
            if isinstance(data, PageResponse):
                return data, None
        resp = _parse(data)
        return resp, resp.status_code
    return PageResponse(status=PageStatus.FAILED, error="Web API async job expired twice"), None


async def _fetch(payload: dict, auth: dict, retries: int, timeout: int):
    """(PageResponse, target status code or None) after up to `retries` attempts."""
    base = (os.environ.get("OXYLABS_BASE_URL") or WEB_API_BASE_URL).rstrip("/")
    client = _get_client()
    last = PageResponse(status=PageStatus.FAILED, error="no attempts")
    for attempt in range(max(1, retries)):
        if attempt:
            await asyncio.sleep(min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5))
        try:
            return await _attempt(client, base, payload, auth, timeout)
        except _Retry as r:
            last = r.resp
    return last, None


_requests_made = 0


def _max_requests() -> Optional[int]:
    try:
        return int(os.environ["DSB_WSA_MAX_REQUESTS"])
    except (KeyError, ValueError):
        return None


def _usage(line: dict) -> None:
    path = os.environ.get("DSB_WSA_USAGE_FILE")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")


def _take_request(url: str) -> bool:
    """Count one request against DSB_WSA_MAX_REQUESTS. False when the cap is reached (logged as refused, so the
    engine can tell a cap cut-off from a crawler that needed exactly the cap)."""
    global _requests_made
    cap = _max_requests()
    if cap is not None and _requests_made >= cap:
        _usage({"refused": True, "url": url})
        return False
    _requests_made += 1  # counted before awaiting, so concurrent calls cannot overshoot the cap
    return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def fetch_page(
    url: str,
    params: Dict[str, Any] = None,
    retries: int = 3,
    timeout: int = 180,
) -> PageResponse:
    """Fetch a page through the Oxylabs Web API (POST /v1/scrape).

    Args:
        url: The URL to fetch
        params: render (True for JS pages; "png" also takes a screenshot), png, geo_location (ISO-2; default: the
            URL's country TLD), user_agent_type ("desktop"/"mobile"). Any other key fails the call with no request
            sent: the Web API has no XHR capture, browser instructions, headers or cookies.
        retries: Number of attempts (default 3)
        timeout: Seconds per attempt, async polling included (default 180)

    A .gz sitemap is read as its uncompressed sibling.

    Returns:
        PageResponse. status is OK only for a 2xx target page with content;
        a 404/410 target is NOT_FOUND; other target 4xx/5xx are FAILED.
    """
    if _binary_url(url):
        return await _read_gz_sitemap(url, params, retries, timeout)
    try:
        payload = _build_payload(url, params)
    except ValueError as e:
        logger.error("%s", e)
        return PageResponse(status=PageStatus.FAILED, error=str(e))
    auth = _auth_kwargs()
    if not _take_request(url):
        return PageResponse(status=PageStatus.FAILED, error="request cap reached")
    resp, target_code = await _fetch(payload, auth, retries, timeout)
    _usage({"ts": _now(), "url": url, "render": payload["run_js"], "types": payload["output"], "status": resp.status,
            "status_code": target_code})  # the target's status; None when the Web API itself failed (not billed)
    return resp


def _binary_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith((".gz", ".gzip"))


def _is_sitemap(text: str) -> bool:
    """A <urlset> or <sitemapindex> document, not an HTML page answering for a sitemap URL."""
    head = re.sub(r"<\?.*?\?>|<!--.*?-->|<!DOCTYPE[^>]*>", "", text[:20000], flags=re.S).lstrip()
    return bool(re.match(r"<(?:[\w-]+:)?(?:urlset|sitemapindex)[\s>/]", head))


async def _read_gz_sitemap(url: str, params, retries: int, timeout: int) -> PageResponse:
    """The Web API has no binary output and mangles gzip, so a .gz sitemap is read as its uncompressed sibling
    (sitemap.xml.gz -> sitemap.xml, kept only when it is a sitemap), else it fails saying what to do."""
    p = urlparse(url)
    sibling = p._replace(path=re.sub(r"\.gz(ip)?$", "", p.path, flags=re.I)).geturl()
    resp = await fetch_page(sibling, params, retries, timeout)
    if resp.status == PageStatus.OK and resp.html_content and _is_sitemap(resp.html_content):
        return resp
    return PageResponse(status=PageStatus.FAILED, error=f"compressed (.gz) sitemap is not readable through the Web "
                                                         f"API; no uncompressed copy at {sibling}; use listing "
                                                         "discovery")
