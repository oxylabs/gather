# Python recipe

Adapt to the repo: its HTTP client (httpx, aiohttp, requests), settings mechanism and test runner. The shape below uses httpx async.

## Client

```python
import asyncio, os, random
import httpx

class WebApiError(Exception):
    pass

class WebApiClient:
    def __init__(self, concurrency: int = 8, timeout: float = 180.0):
        key = os.environ.get("OXYLABS_WEB_API_KEY")
        if not key:
            raise WebApiError("Set OXYLABS_WEB_API_KEY (an Oxylabs Web API key)")
        self._auth = {"headers": {"Authorization": f"Bearer {key}"}}
        self._base = os.environ.get("OXYLABS_BASE_URL", "https://webapi.oxylabs.io").rstrip("/")
        self._sem = asyncio.Semaphore(concurrency)
        self._http = httpx.AsyncClient(timeout=timeout)

    async def _poll(self, request_id: str) -> httpx.Response:
        while True:  # the client timeout bounds each poll; add an overall deadline in production
            await asyncio.sleep(5)
            r = await self._http.get(f"{self._base}/v1/async/scrape/{request_id}", **self._auth)
            if r.status_code != 200 or r.json().get("state", r.json().get("status")) != "pending":
                return r

    async def fetch(self, url: str, profile: dict) -> tuple[str, str | None]:
        """Returns (status, html): status is ok | not_found | failed.
        profile = the pinned source.yaml fetch values in Web API names: {"run_js": bool, "location": "DE", "device": "desktop"}."""
        payload = {"url": url, "output": ["html"], **profile}
        async with self._sem:
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(min(2 ** attempt, 8) + random.random())
                try:
                    r = await self._http.post(f"{self._base}/v1/scrape", json=payload, **self._auth)
                    if r.status_code == 202:
                        r = await self._poll(r.json()["metadata"]["request_id"])
                except httpx.TransportError:
                    continue
                if r.status_code == 401:
                    raise WebApiError("Web API rejected OXYLABS_WEB_API_KEY (401)")
                data = r.json() if r.content else {}
                if r.status_code == 429 and "QUOTA" in str(data.get("title", "")).upper():
                    raise WebApiError("Web API quota used up (429 QUOTA)")
                if r.status_code in (408, 429) or r.status_code >= 500 or data.get("state") == "faulted":
                    continue
                if r.status_code >= 400:  # 400/403/404/405/413: a request the API will never accept
                    return "failed", None
                result = (data.get("results") or [{}])[0]
                code = result.get("metadata", {}).get("statuses", {}).get("http_request", {}).get("code")
                if code in (404, 410):
                    return "not_found", None
                if code is not None and not 200 <= code < 300:
                    return "failed", None
                html = result.get("html")
                return ("ok", html) if html else ("failed", None)
        return "failed", None
```

## Extractor and conformance CLI

```python
# acquisition/<source>/extract.py
import argparse, json, sys
from lxml import html as lxml_html

def parse_title(tree, url): ...
def parse_price(tree, url): ...

FIELDS = {"title": parse_title, "price": parse_price}

def extract(html_text: str, url: str) -> dict:
    tree = lxml_html.fromstring(html_text)
    out = {}
    for name, fn in FIELDS.items():
        try:
            out[name] = fn(tree, url)
        except Exception:
            out[name] = None
    return out

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", required=True)
    ap.add_argument("--url", default="")
    a = ap.parse_args()
    json.dump(extract(open(a.html, encoding="utf-8").read(), a.url), sys.stdout, ensure_ascii=False)
```

Conformance: `mcp__plugin_gather_lab__evaluate(dataset, source, cmd="python acquisition/<source>/extract.py")`.

## Fixture test (pytest)

```python
import gzip, json, pathlib, pytest
from acquisition.shop.extract import extract

FIX = pathlib.Path("datasets/<ds>/sources/<src>/fixtures")

def load_expected(p):
    lines = p.read_text(encoding="utf-8").splitlines()
    url = lines[0].removeprefix("source_url:").strip()
    return url, json.loads("\n".join(lines[2:]))

@pytest.mark.parametrize("exp", sorted(FIX.glob("page_*_expected.txt")), ids=lambda p: p.stem)
def test_fixture(exp):
    url, expected = load_expected(exp)
    stem = exp.name.removesuffix("_expected.txt")
    html = gzip.open(FIX / f"{stem}_rendered.html.gz", "rt", encoding="utf-8").read()
    actual = extract(html, url)
    for field, value in expected.items():
        if value is not None:
            assert actual[field] is not None, field
```

Keep comparisons tolerant (whitespace, 0.5% numeric); the strict per-field scoring is `lab.evaluate`.

## Live smoke test

`mcp__plugin_gather_net__exec(dataset, source, cmd="python -m acquisition.shop.smoke --limit 2", cwd=<repo dir>)`: `OXYLABS_WEB_API_KEY` exists only inside that subprocess.
