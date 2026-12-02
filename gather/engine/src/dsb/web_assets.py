"""Packaged assets served by the local Gather browser interfaces."""

from dsb.crawl import templates_dir


def brand_assets() -> dict[str, tuple[str, bytes]]:
    folder = templates_dir() / "brand"
    types = {"brand.css": "text/css; charset=utf-8", "oxylabs.svg": "image/svg+xml",
             "oxylabs-mark.svg": "image/svg+xml", "instrument-sans.woff2": "font/woff2", "fira-code.woff2": "font/woff2"}
    return {f"/brand/{name}": (kind, (folder / name).read_bytes()) for name, kind in types.items()}
