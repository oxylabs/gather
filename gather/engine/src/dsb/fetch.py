"""Page fetching for explore / fixtures / single pages (ports crawler/agent.py get_html and parser/fetcher.py)."""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import gzip
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlparse

from dsb import html as H
from dsb.providers.webapi import FetchResult, WebApiClient
from dsb.spec import FetchProfile, read_source
from dsb.workspace import atomic_write, atomic_write_json, now_iso, open_inside

MODES = ("explore", "fixture", "single")
THIN_TEXT_CHARS = 500  # visible text below this on a plain fetch => try once rendered (explore only)


# ---------------------------------------------------------------------------
# small helpers shared with other modules
# ---------------------------------------------------------------------------


def is_url_valid(url: str) -> bool:
    url = (url or "").strip()
    if not url or any(c.isspace() for c in url):
        return False
    p = urlparse(url)
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and "." in host and host not in ("localhost", "127.0.0.1")


def host_allowed(url: str, domains: list[str]) -> bool:
    if not domains:
        return True
    host = (urlparse(url).hostname or "").lower()
    return any(host == d.lower() or host.endswith("." + d.lower()) for d in domains)


_PAGE_NUM = re.compile(r"page_(\d+)")


def load_url_map(source_dir: Path) -> dict:
    """url_map.json; a page_stem becomes fixture file names, so anything but page_N is refused."""
    p = Path(source_dir) / "fixtures" / "url_map.json"
    url_map = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    for url, e in url_map.items():
        stem = e.get("page_stem") if isinstance(e, dict) else None
        if stem is not None and not (isinstance(stem, str) and _PAGE_NUM.fullmatch(stem)):
            raise ValueError(f"{p}: the page_stem of {url} is {stem!r}, not page_N; nothing was read or written. "
                             "Ask the user to fix or remove that entry.")
    return url_map


def _taken_stem_numbers(fx: Path, url_map: dict) -> list[int]:
    """Numbers of the stems url_map hands out or files on disk use: a batch that died after writing files
    (cancelled, crashed) must not pass them on to a new URL."""
    names = [e.get("page_stem", "") for e in url_map.values() if isinstance(e, dict)]
    names += [p.name for pat in ("page_*", "screenshots/page_*") for p in fx.glob(pat)]
    return [int(m.group(1)) for n in names if (m := _PAGE_NUM.match(n))]


def read_fixture(source_dir: Path, stem: str, variant: str = "rendered") -> str | None:
    """HTML of fixture `stem` ('page_3'); variant 'rendered' or 'raw'. None when that variant is missing."""
    name = f"{stem}_rendered.html.gz" if variant == "rendered" else f"{stem}.html.gz"
    p = Path(source_dir) / "fixtures" / name
    return gzip.decompress(p.read_bytes()).decode("utf-8", "replace") if p.exists() else None


def _gz_write(path: Path, text: str, root: Path | None = None) -> None:
    atomic_write(path, gzip.compress(text.encode("utf-8"), mtime=0), root)


# ---------------------------------------------------------------------------
# one Web API request with the workspace cache
# ---------------------------------------------------------------------------


def _cache_paths(cache_dir: Path, url: str, kw: dict) -> dict[str, Path]:
    """<sha>.html (uncompressed, so Grep works), .json metadata, .png. png is left out of the key so a screenshot
    sits beside the rendered HTML of the same request."""
    # The payload carries url, run_js, location and device: all of the key.
    payload, _ = WebApiClient.build_request(url, **{**kw, "png": False})
    base = Path(cache_dir) / hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return {"html": base.with_suffix(".html"), "meta": base.with_suffix(".json"), "png": base.with_suffix(".png")}


class _Fetcher:
    def __init__(self, client, profile: FetchProfile, cache_dir: Path, force=False, root: Path | None = None):
        self.client, self.profile, self.cache_dir = client, profile, Path(cache_dir)
        self.force, self.root = force, root

    def kwargs(self, render: bool, png=False) -> dict:
        p = self.profile
        return dict(render="html" if render else None, png=png, geo_location=p.geo_location,
                    user_agent_type=p.user_agent_type)

    async def get(self, url: str, render: bool, png=False) -> tuple[FetchResult, bool, dict[str, Path]]:
        kw = self.kwargs(render, png)
        paths = _cache_paths(self.cache_dir, url, kw)
        if not self.force and all(paths[k].exists() for k in ("html", "meta", *(["png"] if png else []))):
            meta = json.loads(paths["meta"].read_text(encoding="utf-8"))
            return FetchResult("ok", html=paths["html"].read_text(encoding="utf-8", errors="replace"),
                               png=paths["png"].read_bytes() if png else None, **meta), True, paths
        res = await self.client.fetch(url, **kw)
        if res.ok and res.html:
            atomic_write(paths["html"], res.html, self.root)
            atomic_write_json(paths["meta"], {"status_code": res.status_code, "final_url": res.final_url,
                                              "job_id": res.job_id}, self.root)
            if res.png:
                atomic_write(paths["png"], res.png, self.root)
        return res, False, paths


def _thin(html: str | None) -> bool:
    return len(H._visible_text(H._tree(html or ""))) < THIN_TEXT_CHARS


# ---------------------------------------------------------------------------
# modes
# ---------------------------------------------------------------------------


def _sitemap_pattern(url: str) -> str:
    """Keep the entire location literal except for a numbered XML shard suffix in the path."""
    base = re.split(r"[?#]", url, maxsplit=1)[0]
    filename = base.rsplit("/", 1)[-1]
    shard = re.search(r"(?:^|[^0-9%])([0-9]+)(?=\.xml(?:\.gz(?:ip)?)?$)", filename, re.I)
    if not shard:
        return url
    start = len(base) - len(filename)
    return url[:start + shard.start(1)] + "{n}" + url[start + shard.end(1):]


def _location_sample(locations, contains: str, *, group_index=False) -> dict:
    total = matched = 0
    examples = []
    groups = {}
    for location in locations:
        if not location:
            continue
        total += 1
        if contains not in location:
            continue
        matched += 1
        if len(examples) < 3:
            examples.append(location)
        if group_index:
            key = _sitemap_pattern(location)
            if key not in groups:
                groups[key] = {"pattern": key, "count": 0, "first": location}
            group = groups[key]
            group["count"] += 1
            group["last"] = location
    result = {"total": total, "matched": matched, "examples": examples}
    if group_index:
        ordered = sorted(groups.values(), key=lambda group: -group["count"])
        result["groups"] = ordered[:8]
        if len(ordered) > 8:
            result["omitted_groups"] = len(ordered) - 8
    return result


def discovery_view(body: str, url: str, location_contains: str = "") -> dict:
    from lxml import etree

    if urlparse(url).path.lower().endswith("/robots.txt") and not body.lstrip("\ufeff \r\n\t").startswith("<"):
        directives = re.finditer(r"^[ \t]*sitemap[ \t]*:[ \t]*([^#\s]+)", body.lstrip("\ufeff"), re.I | re.M)
        return {"kind": "robots", **_location_sample((m[1] for m in directives), location_contains)}

    if re.search(r"<(?:[\w.-]+:)?(?:sitemapindex|urlset)\b", body):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, encoding="utf-8")
        try:
            root = etree.fromstring(body.encode("utf-8"), parser)
        except etree.XMLSyntaxError as exc:
            return {"kind": "unreadable_xml", "error": str(exc)[:240]}
        name = etree.QName(root)
        if name.localname in ("sitemapindex", "urlset"):
            ns = "{%s}" % name.namespace if name.namespace else ""
            entry = "sitemap" if name.localname == "sitemapindex" else "url"
            locs = ((node.text or "").strip() for node in root.iterfind(f"{ns}{entry}/{ns}loc"))
            return {"kind": name.localname, **_location_sample(locs, location_contains, group_index=entry == "sitemap")}

    digest = H.digest(body, url)
    return {"kind": "page", "title": digest["title"][:160], "h1": digest["h1"],
            "link_groups": digest["link_groups"][:3], "pagination": digest["pagination"][:2],
            "hydration": digest["hydration"], "json_ld_types": digest["json_ld_types"]}


async def _explore_one(f: _Fetcher, url: str, *, escalate: bool, png: bool, discovery: bool,
                       location_contains: str) -> dict:
    forced = png or f.profile.render == "html"
    res, cached, paths = await f.get(url, render=forced, png=png)
    rendered, escalated = forced, False
    # robots.txt, sitemaps, JSON APIs: never JS
    plain_by_nature = urlparse(url).path.lower().endswith((".txt", ".xml", ".gz", ".json"))
    if escalate and not forced and not plain_by_nature and res.status not in ("auth", "quota") \
            and (not res.ok or _thin(res.html)):
        res2, cached2, paths2 = await f.get(url, render=True)
        escalated = True
        if res2.ok or not res.ok:
            res, cached, paths, rendered = res2, cached2, paths2, True
    out = {"url": url, "status": res.status, "status_code": res.status_code, "final_url": res.final_url,
           "rendered": rendered, "escalated": escalated, "cached": cached, "error": res.error}
    if discovery and res.ok and res.html and not res.error:
        outcome = {"url": url, "status": res.status}
        if res.final_url and res.final_url != url:
            outcome["final_url"] = res.final_url
        if escalated or rendered:
            outcome.update(rendered=rendered, escalated=escalated)
        if res.png and paths["png"].exists():
            outcome["png_path"] = str(paths["png"])
        try:
            return {**outcome, **discovery_view(res.html, res.final_url or url, location_contains)}
        except Exception as exc:  # keep every URL outcome, including an unreadable page
            return {**outcome, "digest_error": str(exc)[:240]}
    if res.html:
        out["cache_path"] = str(paths["html"]) if paths["html"].exists() else None
        try:
            out["digest"] = H.digest(res.html, res.final_url or url)["text"]
        except Exception as exc:  # the page is paid for and cached: one unreadable page must not drop the batch
            out["digest_error"] = f"{type(exc).__name__}: {exc}"
    if res.png and paths["png"].exists():
        out["png_path"] = str(paths["png"])
    return out


async def _fixture_one(f: _Fetcher, sd: Path, url: str, entry: dict, *, png: bool) -> dict:
    stem, fx = entry["page_stem"], sd / "fixtures"
    need_raw = f.force or not entry.get("has_raw")
    need_rendered = f.force or not entry.get("has_rendered") or png
    jobs = []
    if need_raw:
        jobs.append(f.get(url, render=False))
    if need_rendered:
        jobs.append(f.get(url, render=True, png=png))
    got = await asyncio.gather(*jobs)
    raw = got[0][0] if need_raw else None
    ren = got[-1][0] if need_rendered else None
    # Keep whichever variant succeeded (the app dropped a good rendered page when raw failed).
    wrote = False
    if raw is not None and raw.ok and raw.html:
        _gz_write(fx / f"{stem}.html.gz", raw.html, f.root)
        entry["has_raw"] = wrote = True
    if ren is not None and ren.ok and ren.html:
        _gz_write(fx / f"{stem}_rendered.html.gz", ren.html, f.root)
        entry["has_rendered"] = wrote = True
    if wrote:  # url_map feeds the fixtures input hash: a call that stored nothing must not claim a fresh fetch
        entry.update(fetched_at=now_iso(), profile=f.profile.to_dict())
    png_path = fx / "screenshots" / f"{stem}.png"
    ren_ok = ren is not None and ren.ok  # a dead URL's capture must not become the next page's screenshot
    if ren_ok and ren.png:
        atomic_write(png_path, ren.png, f.root)
    errors = {k: r.error for k, r in (("raw", raw), ("rendered", ren)) if r is not None and not r.ok}
    best = read_fixture(sd, stem, "rendered") or read_fixture(sd, stem, "raw")
    if best and (need_raw or need_rendered):
        # The app's extractor input (extract_data.py:76-84 + markdown.py), from the rendered variant when present.
        try:
            atomic_write(fx / f"{stem}.md", f"source_url: {url}\n\n" + H.extractor_markdown(best), f.root)
        except Exception as exc:  # derived file: the variants above are paid for and must stay in url_map
            errors["markdown"] = f"{type(exc).__name__}: {exc}"
    # a forced refetch that stored nothing failed, whatever older variants are still there
    ok = bool(entry.get("has_raw") or entry.get("has_rendered")) and (wrote or not f.force)
    return {"url": url, "stem": stem, "status": "ok" if ok else (raw or ren).status,
            "status_code": next((r.status_code for r in (ren, raw) if r is not None), None),
            "has_raw": bool(entry.get("has_raw")), "has_rendered": bool(entry.get("has_rendered")),
            "raw_status": raw.status if raw else "kept", "rendered_status": ren.status if ren else "kept",
            "png_path": str(png_path) if ren_ok and ren.png else None,
            "error": "; ".join(f"{k}: {v}" for k, v in errors.items()) or None}


@contextlib.asynccontextmanager
async def _source_lock(sd: Path, root: Path | None = None):
    """Serialises fixture numbering per source, across coroutines and processes (flock is per open file)."""
    p = sd / "fixtures" / ".lock"
    if root is None:
        p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a+") if root is None else open_inside(root, p) as fh:
        await asyncio.to_thread(fcntl.flock, fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


async def fetch_into(source_dir: Path, cache_dir: Path, urls: list[str], *, mode: str, client, profile: FetchProfile,
                     domains: list[str] | None = None, png=False, force=False, root: Path | None = None,
                     discovery=False, location_contains="") -> list[dict]:
    """Path-level core of fetch_pages.
    force bypasses the cache and, in fixture mode, refetches both variants into the existing page_N files. root: every
    file is written only inside it, checked as it is written."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    sd = Path(source_dir)
    f = _Fetcher(client, profile, cache_dir, force, root)
    ordered = list(dict.fromkeys(u.strip() for u in urls if u and u.strip()))
    results: dict[str, dict] = {}
    todo = []
    for u in ordered:
        if not is_url_valid(u):
            results[u] = {"url": u, "status": "invalid", "error": "not an absolute http(s) URL"}
        elif not host_allowed(u, domains or []):
            results[u] = {"url": u, "status": "refused", "error": f"host not in source domains {domains}"}
        else:
            todo.append(u)

    if mode == "fixture":
        async with _source_lock(sd, root):
            url_map = load_url_map(sd)
            nxt = max(_taken_stem_numbers(sd / "fixtures", url_map), default=0)
            entries = {}
            for u in todo:
                if u in url_map:
                    entries[u] = dict(url_map[u])
                else:
                    nxt += 1
                    entries[u] = {"page_stem": f"page_{nxt}", "has_raw": False, "has_rendered": False}

            async def one(u: str) -> dict:
                r = await _fixture_one(f, sd, u, entries[u], png=png)
                if r["status"] == "ok" and url_map.get(u) != entries[u]:
                    # recorded as each URL lands, so a cancelled or crashed batch keeps the pages it finished
                    url_map[u] = entries[u]
                    atomic_write_json(sd / "fixtures" / "url_map.json", url_map, root)
                return r

            results.update(zip(todo, await asyncio.gather(*(one(u) for u in todo))))
    else:
        escalate = mode == "explore" and profile.render == "auto"
        done = await asyncio.gather(*(_explore_one(f, u, escalate=escalate, png=png, discovery=discovery,
                                                   location_contains=location_contains) for u in todo))
        results.update(zip(todo, done))
    return [results[u] for u in ordered]


def _source_profile(sd: Path) -> tuple[FetchProfile, list[str]]:
    p = sd / "source.yaml"
    if not p.exists():
        return FetchProfile(), []
    s = read_source(p)
    return s.fetch, s.domains


def source_profile(ws, ds: str, src: str) -> FetchProfile:
    """The source's fetch profile (defaults when source.yaml is missing)."""
    return _source_profile(ws.source_dir(ds, src))[0]


def cache_paths(ws, url: str, profile: FetchProfile) -> dict[str, dict[str, Path]]:
    """Explore-cache files for `url` under `profile`: {"raw"|"rendered": {html, meta, png}} (may not exist)."""
    f = _Fetcher(None, profile, ws.state_dir / "cache")
    return {v: _cache_paths(f.cache_dir, url, f.kwargs(v == "rendered")) for v in ("raw", "rendered")}


async def fetch_pages(ws, ds: str, src: str, urls: list[str], *, mode: str, client, png=False,
                      force=False, discovery=False, location_contains="") -> list[dict]:
    """Fetch with the source's profile and domain allowlist; returns metadata only (never page bodies)."""
    sd = ws.source_dir(ds, src)
    profile, domains = _source_profile(sd)
    return await fetch_into(sd, ws.state_dir / "cache", urls, mode=mode, client=client, profile=profile,
                            domains=domains, png=png, force=force, root=ws.root, discovery=discovery,
                            location_contains=location_contains)
