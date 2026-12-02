from urllib.parse import urljoin

from bs4 import BeautifulSoup


def extract_navigation_links(html: str, base_url: str) -> list[str]:
    """Extract navigation/category links from a page.
    Returns a list of absolute URLs."""
    soup = BeautifulSoup(html, "html.parser")
    links = []
    # ... implement based on the plan's selectors, e.g.:
    # for a in soup.select("nav a[href]"):
    #     links.append(urljoin(base_url, a["href"]))
    return links
