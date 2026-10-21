"""RSS 2.0, RSS 1.0 (RDF) and Atom parsing, and feed autodiscovery.

Parsing uses defusedxml with its safe defaults (no entity expansion, no
external entities), like the sitemap parser. The body handed in is already
size-capped by SafeFetcher. Only what signal collection needs is kept:
title, link, publication date, summary text. Atom `updated` is a
modification time and is never used as a publication date (same rule as
JSON-LD dateModified)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import defusedxml.ElementTree as safe_et
from bs4 import BeautifulSoup

from app.discovery.url_normalizer import resolve
from app.signals.dates import parse_datetime
from app.signals.text import collapse, html_to_text, truncate

FEED_CONTENT_TYPES = (
    "application/rss+xml",
    "application/atom+xml",
    "application/rdf+xml",
    "application/xml",
    "text/xml",
)
# Summaries are classified, hashed and (as excerpts) quoted; never stored
# whole. A summary cut at this bound is not "complete" for claim absence.
MAX_SUMMARY_CHARS = 5_000
MAX_TITLE_CHARS = 300

_ATOM = "{http://www.w3.org/2005/Atom}"
_DC_DATE = "{http://purl.org/dc/elements/1.1/}date"
_CONTENT_ENCODED = "{http://purl.org/rss/1.0/modules/content/}encoded"


class FeedParseError(Exception):
    pass


@dataclass(frozen=True)
class FeedEntry:
    title: str
    link: str  # absolute, unvalidated - the caller scopes it
    published_at: datetime | None
    summary: str
    summary_truncated: bool


@dataclass(frozen=True)
class ParsedFeed:
    entries: list[FeedEntry]
    entries_without_link: int


def looks_like_feed(body: bytes) -> bool:
    """Sniffs the root: tolerates a UTF-8 byte order mark, an XML
    declaration, and leading comments before an rss / feed / rdf:RDF root."""
    head = body[:2048].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if head.startswith(b"<?xml"):
        return True
    while head.startswith(b"<!--"):
        end = head.find(b"-->")
        if end < 0:
            return False
        head = head[end + 3 :].lstrip()
    return head.startswith((b"<rss", b"<feed", b"<rdf:rdf"))


def parse_feed(body: bytes, *, base_url: str, max_entries: int) -> ParsedFeed:
    try:
        root = safe_et.fromstring(body)
    except Exception as exc:  # defusedxml raises several types; all mean "not a usable feed"
        raise FeedParseError("could not parse feed XML") from exc

    tag = _local(root.tag)
    if tag == "rss":
        channel = next((child for child in root if _local(child.tag) == "channel"), None)
        if channel is None:
            raise FeedParseError("rss without channel")
        nodes = [(node, _rss_item) for node in channel if _local(node.tag) == "item"]
    elif tag == "RDF":
        nodes = [(node, _rss_item) for node in root if _local(node.tag) == "item"]
    elif tag == "feed" and root.tag.startswith(_ATOM):
        nodes = [(node, _atom_entry) for node in root if node.tag == f"{_ATOM}entry"]
    else:
        raise FeedParseError(f"not a feed: {tag!r}")

    # Built lazily up to max_entries: building an entry (HTML-cleaning its
    # summary) is the expensive part, and a huge feed must not cost it all.
    entries: list[FeedEntry] = []
    without_link = 0
    for node, build in nodes:
        if len(entries) >= max_entries:
            break
        entry = build(node, base_url)
        if entry is None:
            without_link += 1
        else:
            entries.append(entry)
    return ParsedFeed(entries=entries, entries_without_link=without_link)


def discover_feed_links(html: str, *, base_url: str) -> list[str]:
    """<link rel="alternate" type="application/rss+xml|atom+xml" href> in
    document order, resolved, deduplicated. Unvalidated: the caller scopes
    them to the company's own site."""
    soup = BeautifulSoup(html, "html.parser")
    found: list[str] = []
    for link in soup.find_all("link", href=True):
        kind = str(link.get("type") or "").lower()
        if "alternate" in link_rels(link) and kind in (
            "application/rss+xml",
            "application/atom+xml",
        ):
            url = resolve(base_url, str(link["href"]))
            if url not in found:
                found.append(url)
    return found


def link_rels(tag: Any) -> set[str]:
    """A <link>'s rel values, lowercased (BeautifulSoup gives a list or a str)."""
    rel: Any = tag.get("rel") or []
    return {str(value).lower() for value in (rel if isinstance(rel, list) else [rel])}


def _rss_item(node: Any, base_url: str) -> FeedEntry | None:
    fields = {_local(child.tag): child for child in node}
    link = _text(fields.get("link"))
    if not link:
        guid = fields.get("guid")
        # A guid is a link only when it says so (isPermaLink, default true).
        if guid is not None and (guid.get("isPermaLink") or "true").lower() == "true":
            link = _text(guid)
    if not link:
        return None
    published = parse_datetime(_text(fields.get("pubDate"))) or parse_datetime(
        _text(node.find(_DC_DATE))
    )
    summary_node = fields.get("description")
    if summary_node is None:
        summary_node = node.find(_CONTENT_ENCODED)
    return _entry(_text(fields.get("title")), resolve(base_url, link), published, summary_node)


def _atom_entry(node: Any, base_url: str) -> FeedEntry | None:
    link = None
    for candidate in node.findall(f"{_ATOM}link"):
        if (candidate.get("rel") or "alternate") == "alternate" and candidate.get("href"):
            link = candidate.get("href")
            break
    if not link:
        return None
    published = parse_datetime(_text(node.find(f"{_ATOM}published")))
    summary_node = node.find(f"{_ATOM}summary")
    if summary_node is None:
        summary_node = node.find(f"{_ATOM}content")
    return _entry(
        _text(node.find(f"{_ATOM}title")), resolve(base_url, link), published, summary_node
    )


def _entry(
    title: str | None, link: str, published: datetime | None, summary_node: Any
) -> FeedEntry | None:
    clean_title = collapse(html_to_text(title or ""))
    if not clean_title:
        return None
    summary, truncated = truncate(html_to_text(_text(summary_node) or ""), MAX_SUMMARY_CHARS)
    return FeedEntry(
        title=truncate(clean_title, MAX_TITLE_CHARS)[0],
        link=link.strip(),
        published_at=published,
        summary=summary,
        summary_truncated=truncated,
    )


def _text(node: Any) -> str | None:
    if node is None:
        return None
    value = "".join(node.itertext()).strip()
    return value or None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag
