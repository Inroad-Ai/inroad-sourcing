"""Extracts candidate links from the homepage HTML. Output only - nothing
here recursively fetches a link. BeautifulSoup is used for the same
real-world-HTML tolerance inroad-api's job-description parsing already
relies on."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from bs4 import BeautifulSoup

from app.discovery.url_normalizer import resolve
from app.net.fetcher import strip_fragment

logger = logging.getLogger(__name__)

_IGNORED_SCHEMES = ("mailto:", "tel:", "javascript:", "data:")
_MAX_LOGGED_URL_CHARS = 200


@dataclass(frozen=True)
class RawLink:
    url: str
    anchor_text: str | None


def extract_title(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and soup.title.string:
        return soup.title.string.strip() or None
    return None


def extract_language(html: str) -> str | None:
    """The homepage's declared <html lang>, used as the site's default
    language signal. None when absent."""
    soup = BeautifulSoup(html, "html.parser")
    html_tag = soup.find("html")
    if html_tag is None:
        return None
    lang = html_tag.get("lang")
    return lang.strip().lower() or None if isinstance(lang, str) else None


def extract_links(html: str, base_url: str) -> list[RawLink]:
    soup = BeautifulSoup(html, "html.parser")
    seen: set[str] = set()
    links: list[RawLink] = []
    unresolvable = 0

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#"):
            continue
        if any(href.lower().startswith(scheme) for scheme in _IGNORED_SCHEMES):
            continue

        try:
            absolute = strip_fragment(resolve(base_url, href))
        except ValueError:
            # urljoin/urlsplit reject hrefs such as "http://[::1" (an
            # unbalanced IPv6 bracket). One malformed link must neither
            # discard the page's other links nor fail the whole crawl.
            unresolvable += 1
            continue
        if absolute in seen:
            continue
        seen.add(absolute)

        text = anchor.get_text(strip=True) or None
        links.append(RawLink(url=absolute, anchor_text=text))

    if unresolvable:
        # One bounded line per page: a count and the page URL, never the
        # (attacker-controlled) hrefs themselves.
        logger.warning(
            "homepage_parser.unresolvable_links_skipped",
            extra={
                "extra_fields": {
                    "count": unresolvable,
                    "page_url": base_url[:_MAX_LOGGED_URL_CHARS],
                }
            },
        )
    return links
