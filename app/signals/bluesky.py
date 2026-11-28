"""Bluesky Jetstream hiring posts. Pure: parses one stream message and
classifies the post text; nothing here opens a connection.

Only the post text, its time and the links in it are kept. The author is
dropped on purpose (CLAUDE.md: a poster's identity is never kept)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

JETSTREAM_URL = "wss://jetstream2.us-east.bsky.network/subscribe"
JETSTREAM_HOST = "jetstream2.us-east.bsky.network"
POST_COLLECTION = "app.bsky.feed.post"

HIRING_KEYWORDS = (
    "we're hiring",
    "we’re hiring",
    "we are hiring",
    "looking for engineers",
    "first engineer",
    "join our team",
    "open role",
    "hiring a",
    "hiring for",
)

_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_MAX_TEXT = 3000
_MAX_LINKS = 5
# Hosts that are never a company's own site.
_NOT_COMPANY_HOSTS = frozenset(
    {
        "bsky.app",
        "bsky.social",
        "twitter.com",
        "x.com",
        "linkedin.com",
        "github.com",
        "youtube.com",
        "youtu.be",
        "instagram.com",
        "facebook.com",
        "medium.com",
        "substack.com",
        "t.co",
        "bit.ly",
        "lnkd.in",
        "indeed.com",
        "glassdoor.com",
    }
)


@dataclass(frozen=True)
class BlueskyEvent:
    time_us: int
    text: str
    created_at: str | None
    links: tuple[str, ...]


def is_hiring_post(text: str) -> bool:
    lowered = text.lower()
    return any(k in lowered for k in HIRING_KEYWORDS)


def extract_links(text: str) -> list[str]:
    seen: list[str] = []
    for match in _URL.findall(text):
        url = match.rstrip(".,;:!?")
        if url not in seen:
            seen.append(url)
    return seen[:_MAX_LINKS]


def company_host(url: str) -> str | None:
    """The link's host when it could be a company site, else None."""
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    if not host or "." not in host:
        return None
    if host in _NOT_COMPANY_HOSTS or any(host.endswith("." + h) for h in _NOT_COMPANY_HOSTS):
        return None
    return host


def parse_event(data: bytes | str) -> BlueskyEvent | None:
    """A newly created post, or None for anything else or anything malformed."""
    try:
        msg = json.loads(data)
        if msg.get("kind") != "commit":
            return None
        commit = msg["commit"]
        if commit.get("operation") != "create" or commit.get("collection") != POST_COLLECTION:
            return None
        record = commit["record"]
        text = record.get("text")
        time_us = int(msg["time_us"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    text = text[:_MAX_TEXT]
    links = extract_links(text)
    for facet in record.get("facets") or []:
        for feature in (facet.get("features") or []) if isinstance(facet, dict) else []:
            uri = feature.get("uri") if isinstance(feature, dict) else None
            if (
                isinstance(uri, str)
                and uri.startswith(("http://", "https://"))
                and uri not in links
            ):
                links.append(uri)
    created = record.get("createdAt")
    return BlueskyEvent(
        time_us=time_us,
        text=text,
        created_at=created if isinstance(created, str) else None,
        links=tuple(links[:_MAX_LINKS]),
    )
