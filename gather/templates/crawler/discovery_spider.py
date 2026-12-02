from urllib.parse import urljoin

from bs4 import BeautifulSoup


def extract_item_urls(html: str, base_url: str) -> dict:
    """Extract item URLs and pagination from a listing page.
    Returns a dict with 'items' (list of absolute URLs), 'next_page' (URL or None) and
    'last_page' (the highest page number the pager shows, or None when it shows none:
    a chain that stops before it is read twice and flagged)."""
    soup = BeautifulSoup(html, "html.parser")
    results = {"items": [], "next_page": None, "last_page": None}
    # ... implement based on the plan's selectors, e.g.:
    # results["items"] = [urljoin(base_url, a["href"]) for a in soup.select("a.product-card[href]")]
    # nxt = soup.select_one("a[rel=next][href]")
    # results["next_page"] = urljoin(base_url, nxt["href"]) if nxt else None
    # nums = [int(a.get_text(strip=True)) for a in soup.select(".pagination a") if a.get_text(strip=True).isdigit()]
    # results["last_page"] = max(nums, default=None)
    return results
