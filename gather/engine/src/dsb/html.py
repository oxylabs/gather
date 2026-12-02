"""HTML views for the model: simplified HTML, page digest, links, structured data, markdown, probes, element context,
plus the mermaid sanity check. Ported from the app's crawler/agent.py, json_parser/markdown.py, hint_extractor.py,
json_schema/field_suggest.py and dataset-builder-cli diagram.py."""
from __future__ import annotations

import json
import re
import warnings
from collections import Counter
from typing import Any
from urllib.parse import parse_qsl, urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from lxml import etree
from lxml import html as lxml_html
from markdownify import MarkdownConverter

# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------

# huge_tree: libxml2's default limits (nesting depth 256, 10 MB text nodes) silently drop the rest of the page
_PARSER = lxml_html.HTMLParser(encoding="utf-8", remove_comments=True, huge_tree=True)


def _tree(html: str):
    """lxml document or None. Encoded to bytes so an XML encoding declaration doesn't make lxml refuse str input."""
    if not html or not html.strip():
        return None
    try:
        return lxml_html.document_fromstring(html.encode("utf-8", "replace"), parser=_PARSER)
    except (etree.ParserError, ValueError):
        return None


def _soup(html: str, parser: str) -> BeautifulSoup:
    with warnings.catch_warnings():  # pages with an <?xml?> prolog are still HTML
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        return BeautifulSoup(html, parser)


def _norm(text: str) -> str:
    return " ".join((text or "").split())


# ---------------------------------------------------------------------------
# simplify (crawler/agent.py:_simplify_html)
# ---------------------------------------------------------------------------

_KEEP_TAGS = {"div", "span", "ul", "li", "a", "p", "h1", "h2", "h3", "section", "main", "article", "table", "tr",
              "td", "th", "nav", "header", "footer", "button",
              "link", "select", "option"}  # added: link[rel=next/prev], option[value] (pagination, variants)
_KEEP_ATTRS = {"id", "class", "href", "data-testid", "itemprop", "aria-label", "role", "rel"}
_URLISH = re.compile(r"^(https?://|/)[^\s]*$")


def simplify(html: str, limit: int = 35000) -> str:
    if not html:
        return ""
    try:
        soup = _soup(html, "html.parser")
        for tag in soup(["script", "style", "svg", "path", "img", "meta", "noscript"]):
            tag.decompose()
        for tag in soup("link"):
            if not {"next", "prev"} & set(tag.get("rel") or []):
                tag.decompose()
        for tag in soup.find_all(True):
            if tag.name not in _KEEP_TAGS:
                tag.unwrap()
                continue
            keep = {}
            for k, v in tag.attrs.items():
                if k in _KEEP_ATTRS or (k == "value" and tag.name == "option"):
                    keep[k] = v
                elif k.startswith("data-") and isinstance(v, str) and _URLISH.match(v.strip()):
                    keep[k] = v  # data-href / data-url style links that JS turns into navigation
            tag.attrs = keep
        content = soup.body if soup.body else soup
        out = str(content)
    except Exception:
        out = html
    return out[:limit]


# ---------------------------------------------------------------------------
# links / digest
# ---------------------------------------------------------------------------


def _abs_url(base: str, href: str) -> str | None:
    """Absolute URL without fragment; None when urllib rejects the href ('https://host]', '//[[template]]/x')."""
    try:
        url = urldefrag(urljoin(base, href.strip()))[0]
        urlparse(url)  # urljoin returns href unparsed when base is empty
    except ValueError:
        return None
    return url


def _href_path(href: str) -> str:
    try:
        return urlparse(href).path
    except ValueError:
        return ""


def links(html: str, base: str) -> list[dict]:
    """Absolute http(s) anchor targets in document order, deduplicated, fragments dropped: [{url, text}]."""
    tree = _tree(html)
    if tree is None:
        return []
    seen: dict[str, dict] = {}
    for a in tree.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        url = _abs_url(base, href)
        if url is None or urlparse(url).scheme not in ("http", "https"):
            continue
        text = _norm(a.text_content())[:120] or _norm(a.get("aria-label") or a.get("title") or "")[:120]
        if url not in seen:
            seen[url] = {"url": url, "text": text}
        elif not seen[url]["text"] and text:
            seen[url]["text"] = text
    return list(seen.values())


_ID_SEG = re.compile(r"^(?=.*\d)[A-Za-z0-9_.-]+$")


def url_pattern(url: str, page_host: str | None = None) -> str:
    """Path template used to group links: digits -> {n}, id-like/long slug segments -> {id}/{slug}."""
    p = urlparse(url)
    segs = []
    for s in p.path.split("/"):
        if not s:
            continue
        if s.isdigit():
            segs.append("{n}")
        elif _ID_SEG.match(s) and sum(c.isdigit() for c in s) >= 3:
            segs.append("{id}")
        elif len(s) > 30 or s.count("-") >= 3:
            segs.append("{slug}")
        else:
            segs.append(s)
    pat = "/" + "/".join(segs)
    if p.query:
        pat += "?" + "&".join(sorted({k + "=" for k, _ in parse_qsl(p.query, keep_blank_values=True)}))
    host = (p.hostname or "").lower()
    return pat if host == (page_host or "").lower() else f"{host}{pat}"


_NEXT_TEXT = re.compile(r"^(next|next page|weiter|suivant|siguiente|avanti|volgende|nästa|›|»|>|→|>>|load more|show more)$",
                        re.I)
_PAGE_PARAM = re.compile(r"(?:^|[?&])(page|p|pg|pagenumber|pageindex|offset|start)=\d+", re.I)
_PAGE_PATH = re.compile(r"/(page|p)/\d+/?$", re.I)


def pagination_candidates(html: str, base: str, limit: int = 10) -> list[dict]:
    tree = _tree(html)
    if tree is None:
        return []
    out: dict[str, dict] = {}

    def add(href, text, why):
        url = _abs_url(base, href)
        if url and url != base and url not in out and len(out) < limit:
            out[url] = {"url": url, "text": text, "why": why}

    for el in tree.xpath("//link[@rel][@href] | //a[@rel][@href]"):
        if "next" in (el.get("rel") or "").lower().split():
            add(el.get("href"), _norm(el.text_content())[:40], "rel=next")
    for a in tree.xpath("//a[@href]"):
        text = _norm(a.text_content())[:40]
        label = _norm(a.get("aria-label") or "")
        href = a.get("href")
        if _NEXT_TEXT.match(text) or re.search(r"\bnext\b", label, re.I):
            add(href, text or label, "next text")
        elif _PAGE_PARAM.search(href) or _PAGE_PATH.search(_href_path(href)):
            add(href, text, "page param")
    return list(out.values())


_HYDRATION = ("__NEXT_DATA__", "__NUXT__", "__NUXT_DATA__", "__INITIAL_STATE__", "__APOLLO_STATE__",
              "__PRELOADED_STATE__", "__remixContext", "__staticRouterHydrationData")


def digest(html: str, url: str) -> dict:
    """Compact page overview; d['text'] is a <=3k-char rendering of the rest."""
    tree = _tree(html)
    host = urlparse(url).hostname
    title = _norm(tree.findtext(".//title") or "") if tree is not None else ""
    body_text = _visible_text(tree)
    groups: dict[str, list[str]] = {}
    for link in links(html, url):
        groups.setdefault(url_pattern(link["url"], host), []).append(link["url"])
    link_groups = sorted(({"pattern": p, "count": len(u), "examples": u[:2]} for p, u in groups.items()),
                         key=lambda g: -g["count"])[:25]
    st = structured(html)
    d = {
        "url": url,
        "title": title,
        "html_chars": len(html or ""),
        "text_chars": len(body_text),
        "h1": [_norm(h.text_content())[:120] for h in tree.iter("h1")][:3] if tree is not None else [],
        "link_groups": link_groups,
        "pagination": pagination_candidates(html, url),
        "json_ld_types": [t for blk in st["json_ld"] for t in _ld_types(blk)][:10],
        "hydration": sorted(st["hydration"]) + [f"json:{s['id']}" for s in st["json_scripts"] if s.get("id")][:5],
    }
    lines = [f"{title or '(no title)'}  [{url}]",
             f"html {d['html_chars']} chars, visible text {d['text_chars']} chars"]
    if d["h1"]:
        lines.append("h1: " + " | ".join(d["h1"]))
    if d["json_ld_types"] or d["hydration"]:
        lines.append(f"structured: json-ld {d['json_ld_types'] or '-'}; hydration {d['hydration'] or '-'}")
    if d["pagination"]:
        lines.append("pagination: " + "; ".join(f"{p['url']} ({p['why']})" for p in d["pagination"][:4]))
    lines.append("link groups (pattern  count  examples):")
    for g in link_groups:
        lines.append(f"  {g['pattern']}  {g['count']}  " + "  ".join(g["examples"]))
    text = "\n".join(lines)
    d["text"] = text if len(text) <= 3000 else text[:2990] + "\n…"
    return d


def _visible_text(tree) -> str:
    if tree is None:
        return ""
    body = tree.find(".//body")
    node = body if body is not None else tree
    parts = [t for t in node.xpath(".//text()[not(ancestor::script) and not(ancestor::style) and "
                                   "not(ancestor::noscript) and not(ancestor::template)]")]
    return _norm(" ".join(parts))


def _ld_types(block) -> list[str]:
    out = []
    items = block if isinstance(block, list) else (block.get("@graph") or [block]) if isinstance(block, dict) else []
    for it in items:
        if isinstance(it, dict) and it.get("@type"):
            t = it["@type"]
            out += t if isinstance(t, list) else [t]
    return [str(t) for t in out]


# ---------------------------------------------------------------------------
# structured data (json_parser/markdown.py pruning)
# ---------------------------------------------------------------------------

_PRUNE_MAX_STR_LEN = 200
_PRUNE_ARRAY_HEAD = 4
_PRUNE_ARRAY_TAIL = 4
_MAX_CHARS_PER_BLOCK = 7000
_USEFUL_META_NAMES = {"description", "author", "keywords"}
_USEFUL_OG_PROPS = {"og:title", "og:description", "og:url"}


def prune_json(value: Any) -> Any:
    """Recursively cap string lengths and array sizes (head + tail kept, middle summarised)."""
    if isinstance(value, str):
        return value[:_PRUNE_MAX_STR_LEN] + "…" if len(value) > _PRUNE_MAX_STR_LEN else value
    if isinstance(value, list):
        keep = _PRUNE_ARRAY_HEAD + _PRUNE_ARRAY_TAIL
        if len(value) <= keep:
            return [prune_json(v) for v in value]
        omitted = len(value) - keep
        return ([prune_json(v) for v in value[:_PRUNE_ARRAY_HEAD]] + [f"… ({omitted} more)"]
                + [prune_json(v) for v in value[-_PRUNE_ARRAY_TAIL:]])
    if isinstance(value, dict):
        return {k: prune_json(v) for k, v in value.items()}
    return value


def _clip_json_ld_block(raw: str) -> str:
    try:
        pruned = json.dumps(prune_json(json.loads(raw)), ensure_ascii=False)
    except Exception:
        pruned = raw  # unparseable (e.g. several concatenated blobs): plain char clip
    if len(pruned) > _MAX_CHARS_PER_BLOCK:
        pruned = pruned[:_MAX_CHARS_PER_BLOCK] + " …"
    return pruned


_ASSIGN = re.compile(r"window\.(__[A-Za-z_]+__|__remixContext|__staticRouterHydrationData)\s*=\s*")


def structured(html: str) -> dict:
    """JSON-LD, useful meta, __NEXT_DATA__, other hydration blobs and application/json scripts, all pruned."""
    out: dict = {"json_ld": [], "meta": {}, "next_data": None, "hydration": {}, "json_scripts": []}
    tree = _tree(html)
    if tree is None:
        return out
    for script in tree.iter("script"):
        stype = (script.get("type") or "").lower()
        raw = (script.text or "").strip()
        if not raw:
            continue
        if stype == "application/ld+json":
            try:
                out["json_ld"].append(prune_json(json.loads(raw)))
            except ValueError:
                out["json_ld"].append(_clip_json_ld_block(raw))
        elif script.get("id") == "__NEXT_DATA__":
            out["hydration"]["__NEXT_DATA__"] = True
            try:
                out["next_data"] = prune_json(json.loads(raw))
            except ValueError:
                out["next_data"] = raw[:_MAX_CHARS_PER_BLOCK]
        elif stype == "application/json":
            try:
                data = prune_json(json.loads(raw))
            except ValueError:
                data = raw[:500]
            out["json_scripts"].append({"id": script.get("id"), "data": data})
        else:
            for m in _ASSIGN.finditer(raw):
                name = m.group(1)
                try:
                    val, _ = json.JSONDecoder().raw_decode(raw, m.end())
                    out["hydration"][name] = prune_json(val)
                except ValueError:  # JS expression, e.g. Nuxt's (function(a,b){...}): just flag it
                    out["hydration"][name] = raw[m.end():m.end() + 300] + "…"
    for meta in tree.iter("meta"):
        name = (meta.get("name") or "").lower()
        prop = (meta.get("property") or "").lower()
        content = (meta.get("content") or "").strip()
        if content and (name in _USEFUL_META_NAMES or prop in _USEFUL_OG_PROPS or prop.startswith("product:")):
            out["meta"][prop or name] = content
    return out


def _structured_block(html: str) -> str:
    """The <structured_data> appendix of json_parser/markdown.py:_extract_structured_data."""
    tree = _tree(html)
    if tree is None:
        return ""
    parts = []
    for script in tree.iter("script"):
        raw = (script.text or "").strip()
        if script.get("type") == "application/ld+json" and raw:
            parts.append(f"<json_ld>{_clip_json_ld_block(raw)}</json_ld>")
    meta_lines = []
    for meta in tree.iter("meta"):
        name = (meta.get("name") or "").lower()
        prop = (meta.get("property") or "").lower()
        content = (meta.get("content") or "").strip()
        if content and (name in _USEFUL_META_NAMES or prop in _USEFUL_OG_PROPS):
            meta_lines.append(f'  <meta name="{prop or name}" content="{content}" />')
    if meta_lines:
        parts.append("<meta_tags>\n" + "\n".join(meta_lines) + "\n</meta_tags>")
    return "\n<structured_data>\n" + "\n".join(parts) + "\n</structured_data>" if parts else ""


# ---------------------------------------------------------------------------
# markdown (json_parser/markdown.py:fit_html_to_markdown; characters instead of litellm tokens)
# ---------------------------------------------------------------------------


def _markdown(html: str, **options) -> str:
    """markdownify recurses once per nesting level, and html.parser nests unclosed <li>/<p> (valid HTML) without
    bound, so ~490 of them overflow the stack. Retry on lxml's normalised tree (it closes optional end tags),
    then fall back to the visible text."""
    try:
        return MarkdownConverter(**options).convert(html)
    except RecursionError:
        pass
    tree = _tree(html)
    if tree is None:
        return ""
    try:
        return MarkdownConverter(**options).convert(etree.tostring(tree, encoding="unicode", method="html"))
    except RecursionError:
        return _visible_text(tree)


_FULL_JSON_LD_CHARS = 60_000


def json_ld_full(html: str) -> str:
    """The JSON-LD blocks that <structured_data> had to prune ("… (N more)", clipped strings), whole: extractors
    must see every variant and size to check them. Empty when nothing was pruned."""
    tree = _tree(html)
    if tree is None:
        return ""
    parts = []
    for script in tree.iter("script"):
        raw = (script.text or "").strip()
        if (script.get("type") or "").lower() != "application/ld+json" or not raw:
            continue
        try:
            value = json.loads(raw, strict=False)  # raw newlines inside strings are common in review texts
        except ValueError:
            continue
        if prune_json(value) != value or len(json.dumps(value, ensure_ascii=False)) > _MAX_CHARS_PER_BLOCK:
            parts.append(json.dumps(value, ensure_ascii=False, indent=1))
    text = "\n".join(parts)
    if len(text) > _FULL_JSON_LD_CHARS:
        text = text[:_FULL_JSON_LD_CHARS] + f"\n… (cut at {_FULL_JSON_LD_CHARS} characters)"
    return f"\n<json_ld_full>\n{text}\n</json_ld_full>\n" if text else ""


def extractor_markdown(html: str) -> str:
    """What extractor agents read for a page: to_markdown (the app's input) plus the unpruned JSON-LD."""
    return to_markdown(html) + json_ld_full(html) if html else ""


def to_markdown(html: str, max_chars: int | None = None) -> str:
    if not html:
        return ""
    structured_data = _structured_block(html)
    out = _markdown(html, heading_style="ATX") + "\n\n" + structured_data
    if max_chars is None or len(out) <= max_chars:
        return out
    body = _markdown(html, heading_style="ATX", strip=["a"])
    out = body + structured_data
    if len(out) <= max_chars:
        return out
    # Keep structured_data whole; trim the body around its middle.
    keep = max(0, max_chars - len(structured_data))
    start = (len(body) - keep) // 2
    return body[start:start + keep] + structured_data


# ---------------------------------------------------------------------------
# probe / element context / hint markdown
# ---------------------------------------------------------------------------


def probe(html: str, selector: str, limit: int = 50) -> list[dict]:
    """Distinct values matched by an XPath (or CSS when prefixed 'css:') with occurrence counts, in page order."""
    selector = selector.strip()
    values: list[str] = []
    if selector.startswith("css:"):
        soup = _soup(html or "", "lxml")
        values = [_norm(el.get_text(" ")) for el in soup.select(selector[4:].strip())]
    else:
        tree = _tree(html)
        if tree is None:
            return []
        try:
            res = tree.xpath(selector)
        except etree.XPathError as e:
            raise ValueError(f"invalid XPath {selector!r}: {e}") from e
        if not isinstance(res, list):
            res = [res]  # count(), string() ...
        for r in res:
            values.append(_norm(r.text_content()) if hasattr(r, "text_content") else _norm(str(r)))
    counts = Counter(values)
    seen, out = set(), []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append({"text": v[:300], "count": counts[v]})
            if len(out) >= limit:
                break
    return out


_VALUE_SELECTOR_RE = re.compile(r"(?P<suffix>(?P<text_selector>//?text)\(\)|/@(?P<attr>[\w*:-]+))(?![\w*:\-/'\"])")
_KEEP_ATTR = "_keep_"
_JSON_VALUE_RE = re.compile(r"^\s*[\[{]")


def element_context(html: str, xpath: str, max_chars: int = 6000) -> str | None:
    """The matched element's subtree inside its ancestor chain (siblings removed, ancestor JSON attrs elided).
    Falls back to the bare subtree when that is still over max_chars. None when nothing matches."""
    tree = _tree(html)
    if tree is None:
        return None
    try:
        nodes = tree.xpath(_VALUE_SELECTOR_RE.sub("", xpath).strip())
    except etree.XPathError:
        return None
    nodes = [n for n in (nodes if isinstance(nodes, list) else []) if hasattr(n, "iterdescendants")]
    if not nodes:
        return None
    el = nodes[0]
    cur = el
    while cur is not None:
        cur.set(_KEEP_ATTR, "1")
        cur = cur.getparent()
    for desc in el.iterdescendants():
        if isinstance(desc.tag, str):
            desc.set(_KEEP_ATTR, "1")
    for element in reversed(list(tree.iterdescendants())):
        if element.get(_KEEP_ATTR) != "1" and element.getparent() is not None:
            element.getparent().remove(element)
    el_and_desc = {el, *el.iterdescendants()}
    for element in [tree, *tree.iterdescendants()]:
        if element in el_and_desc or not isinstance(element.tag, str):
            continue
        for k, v in list(element.attrib.items()):
            if k != _KEEP_ATTR and _JSON_VALUE_RE.match(v):
                element.attrib[k] = "[json]"
    for element in [tree, *tree.iterdescendants()]:
        if isinstance(element.tag, str):
            element.attrib.pop(_KEEP_ATTR, None)
    raw = etree.tostring(tree, encoding="unicode", method="html")
    if len(raw) <= max_chars:
        return raw
    fallback = etree.tostring(el, encoding="unicode", method="html", with_tail=False)
    return fallback if len(fallback) <= max_chars else fallback[:max_chars] + "\n... (truncated)"


def _apply_xpath(tree, xpath: str) -> str | None:
    """hint_extractor.py:_apply_xpath: markdown of the first element an XPath matches, or None."""
    try:
        results = tree.xpath(xpath)
    except etree.XPathError:
        return None
    if not isinstance(results, list) or not results:
        return None
    el = results[0]
    if not hasattr(el, "tag"):
        return str(el).strip()
    return _markdown(etree.tostring(el, encoding="unicode", method="html", with_tail=False)).strip()


def xpath_markdown(html: str, xpath: str) -> str | None:
    """Markdown of the first element an XPath hint matches (hint_extractor.py:_apply_xpath); stored hints use this."""
    tree = _tree(html)
    return None if tree is None else _apply_xpath(tree, xpath)


def hint_subtrees(html: str, hints: dict[str, list[str]], max_chars: int = 6000) -> dict[str, str]:
    """{field: markdown} of the first hint XPath that matches per field (hint_extractor.py:66-118); fields whose
    hints match nothing are left out."""
    tree = _tree(html)
    out: dict[str, str] = {}
    if tree is None:
        return out
    for field, xpaths in hints.items():
        for xp in xpaths or []:
            md = _apply_xpath(tree, xp.strip()) if xp and xp.strip() else None
            if md is not None:
                out[field] = md if len(md) <= max_chars else md[:max_chars] + "\n... (truncated)"
                break
    return out


# ---------------------------------------------------------------------------
# mermaid (dataset-builder-cli diagram.py:validate_diagram)
# ---------------------------------------------------------------------------

_DIAGRAM_HEADERS = ("flowchart", "graph", "sequenceDiagram", "classDiagram", "stateDiagram", "stateDiagram-v2",
                    "erDiagram", "journey", "gantt", "pie", "mindmap", "timeline", "gitGraph", "C4Context",
                    "C4Container", "C4Component", "quadrantChart", "requirementDiagram")


def _count_unquoted(text: str, char: str) -> int:
    count, in_string, escape = 0, False, False
    for c in text:
        if escape:
            escape = False
        elif c == "\\":
            escape = True
        elif c == '"':
            in_string = not in_string
        elif not in_string and c == char:
            count += 1
    return count


def validate_mermaid(src: str) -> list[str]:
    """Structural warnings (empty on success): diagram header and unbalanced brackets outside quotes."""
    text = (src or "").strip()
    if not text:
        return ["empty diagram"]
    warnings = []
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    head = first.split()[0] if first else ""
    if head not in _DIAGRAM_HEADERS:
        warnings.append(f"first non-empty line should start with one of: {', '.join(_DIAGRAM_HEADERS[:6])}, …  "
                        f"(got: {head!r})")
    for o, c in (("[", "]"), ("(", ")"), ("{", "}")):
        opens, closes = _count_unquoted(text, o), _count_unquoted(text, c)
        if opens != closes:
            warnings.append(f"unbalanced {o}{c} ({opens} open, {closes} close)")
    return warnings
