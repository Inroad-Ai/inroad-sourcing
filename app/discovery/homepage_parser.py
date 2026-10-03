"""Extracts candidate links from the homepage HTML. Output only - nothing
here recursively fetches a link. BeautifulSoup is used for the same
real-world-HTML tolerance inroad-api's job-description parsing already
relies on."""

from __future__ import annotations

from dataclasses import dataclass

from bs4 import BeautifulSoup

from app.discovery.url_normalizer import resolve
from app.net.fetcher import strip_fragment

_IGNORED_SCHEMES = ("mailto:", "tel:", "javascript:", "data:")


@dataclass(frozen=True)
class RawLink:
    url: str
    anchor_text: str | None


def extract_title(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and soup.title.string:
        return soup.title.string.strip() or None
    return None


def extract_links(html: str, base_url: str) -> list[RawLink]:
    soup = BeautifulSoup(html, "html.parser")
    seen: set[str] = set()
    links: list[RawLink] = []

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#"):
            continue
        if any(href.lower().startswith(scheme) for scheme in _IGNORED_SCHEMES):
            continue

        absolute = strip_fragment(resolve(base_url, href))
        if absolute in seen:
            continue
        seen.add(absolute)

        text = anchor.get_text(strip=True) or None
        links.append(RawLink(url=absolute, anchor_text=text))

    return links
