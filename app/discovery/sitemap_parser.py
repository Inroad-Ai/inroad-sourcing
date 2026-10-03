"""Sitemap and sitemap-index XML parsing. defusedxml.ElementTree.fromstring
is used with its default (safe) settings - entity expansion and external
entity resolution are forbidden, no exceptions. The byte stream it parses
is already size-bounded by SafeFetcher before it ever reaches here (both
raw and, for gzip, decompressed bytes), so a document that got this far is
already within max_response_bytes/max_decompressed_bytes - this module
only needs to guard against sitemap-index depth/count, not raw size."""

from __future__ import annotations

from dataclasses import dataclass

import defusedxml.ElementTree as safe_et

from app.domain.website_discovery import DiscoveryFailureReason

_SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


class SitemapParseError(Exception):
    def __init__(self, reason: DiscoveryFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class ParsedSitemap:
    """Exactly one of url_entries / sitemap_index_urls is non-empty,
    depending on whether this document was a <urlset> or a
    <sitemapindex>."""

    url_entries: list[str]
    sitemap_index_urls: list[str]


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_sitemap_xml(xml_bytes: bytes) -> ParsedSitemap:
    try:
        root = safe_et.fromstring(xml_bytes)
    except Exception as exc:
        raise SitemapParseError(
            DiscoveryFailureReason.MALFORMED_SITEMAP, f"could not parse sitemap XML: {exc}"
        ) from exc

    root_tag = _local_tag(root.tag)

    if root_tag == "sitemapindex":
        locs = [
            loc.text.strip()
            for sitemap_el in root
            if _local_tag(sitemap_el.tag) == "sitemap"
            for loc in sitemap_el
            if _local_tag(loc.tag) == "loc" and loc.text and loc.text.strip()
        ]
        return ParsedSitemap(url_entries=[], sitemap_index_urls=locs)

    if root_tag == "urlset":
        locs = [
            loc.text.strip()
            for url_el in root
            if _local_tag(url_el.tag) == "url"
            for loc in url_el
            if _local_tag(loc.tag) == "loc" and loc.text and loc.text.strip()
        ]
        return ParsedSitemap(url_entries=locs, sitemap_index_urls=[])

    raise SitemapParseError(
        DiscoveryFailureReason.MALFORMED_SITEMAP,
        f"unexpected sitemap root element: {root_tag!r}",
    )
