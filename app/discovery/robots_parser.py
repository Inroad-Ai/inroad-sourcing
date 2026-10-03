"""Minimal robots.txt parsing for the one thing website discovery needs
from it: Sitemap: declarations. This is not a crawl-policy engine (no
Disallow/Allow interpretation) - that's a different, future concern."""

from __future__ import annotations

from app.discovery.url_normalizer import resolve


def extract_sitemap_urls(robots_text: str, *, base_url: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    for raw_line in robots_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue

        key, _, value = line.partition(":")
        if key.strip().lower() != "sitemap":
            continue

        candidate = value.strip()
        if not candidate:
            continue

        absolute = resolve(base_url, candidate)
        if absolute not in seen:
            seen.add(absolute)
            urls.append(absolute)

    return urls
