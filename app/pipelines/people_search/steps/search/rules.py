"""Sorting web results by code: a company's own team page, an event, a list
of companies, an article about people, or nothing we use."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.pipelines.people_search.core.state import Hit
from app.pipelines.people_search.schemas.search import FoundCompany, SourceKind

# Sites we never read people from.
STOP_HOSTS = frozenset(
    {
        "linkedin.com",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "youtube.com",
        "wikipedia.org",
        "linktr.ee",
    }
)
EVENT_HOSTS = frozenset({"lu.ma", "sessionize.com", "eventbrite.com", "meetup.com"})
_TEAM_WORDS = re.compile(r"\b(team|about|leadership|founders|people)\b", re.IGNORECASE)
_EVENT_WORDS = re.compile(r"\b(speakers?|agenda|lineup|line-up)\b", re.IGNORECASE)
_LIST_TITLE = re.compile(r"^\s*(top|best)\s+\d+\b", re.IGNORECASE)
_PEOPLE_WORDS = re.compile(
    r"\b(interview|profile|meet|founders?|ceo|cto|leaders?|speakers?|people|who|"
    r"women|men|engineers?|managers?|designers?|researchers?|investors?|organizers?)\b",
    re.IGNORECASE,
)


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _on(host: str, domains: frozenset[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def is_stop_host(host: str) -> bool:
    return _on(host, STOP_HOSTS)


def classify(
    url: str, title: str, snippet: str = "", roles: list[str] | None = None
) -> SourceKind | None:
    """None: a stop-list host, or a page with no sign of people."""
    host = host_of(url)
    if not host or _on(host, STOP_HOSTS):
        return None
    path = urlsplit(url).path
    if _on(host, EVENT_HOSTS) or _EVENT_WORDS.search(title):
        return "event"
    if _LIST_TITLE.search(title):
        return "list"
    if _TEAM_WORDS.search(path.replace("-", " ").replace("/", " ")) or _TEAM_WORDS.search(title):
        return "company_site"
    text = f"{title} {snippet}"
    if _PEOPLE_WORDS.search(text) or any(r.lower() in text.lower() for r in roles or []):
        return "article"
    return None


def company_of(hit: Hit) -> FoundCompany:
    """A team page's company: the site's own name from the title, else its host."""
    name = re.split(r"\s+[|\-\u2013:\u00b7]\s+", hit.title)[-1].strip() if hit.title else ""
    if not name or _TEAM_WORDS.fullmatch(name.lower()) or len(name) > 80:
        name = hit.host.split(".")[0].capitalize()
    return FoundCompany(
        domain=hit.host, name=name, source_url=hit.url, why=hit.title[:160] or hit.host
    )
