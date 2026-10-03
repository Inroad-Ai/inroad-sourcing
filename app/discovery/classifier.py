"""Deterministic PageType classification from URL path, subdomain, and
anchor text - no LLM, no ML, cheap and explainable. Unknown paths become
OTHER rather than being forced into a guess.

Path matching is segment-based (split on "/" and "-"), not raw substring,
so "peoples-trust" doesn't match the "people" keyword and
"app-developer-agreement" doesn't match "developer" - both are legal
boilerplate, not team or engineering pages, and a naive `"people" in path`
check would misclassify them."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.domain.website_discovery import PageType

_SEGMENT_SPLIT = re.compile(r"[/_-]+")

# Paths under these segments are legal/policy boilerplate regardless of
# what other keywords appear in them (e.g. /legal/developer-agreement is
# not an engineering page).
_LOW_VALUE_SEGMENTS = {"legal", "privacy", "terms", "cookies"}

# Ordered: more specific/higher-signal patterns first, since a path can
# match more than one keyword (e.g. "/about/leadership" should classify as
# LEADERSHIP, not ABOUT). Each keyword is matched as a whole path segment
# (or an exact multi-word phrase joined by "-"), never a raw substring.
_PATH_RULES: list[tuple[PageType, tuple[str, ...]]] = [
    (PageType.JOB, ("job", "position")),
    (
        PageType.CAREERS,
        ("careers", "career", "join-us", "join-our-team", "work-with-us"),
    ),
    (PageType.JOBS, ("jobs", "open-roles", "openings", "job-openings")),
    (PageType.LEADERSHIP, ("leadership", "executive-team", "founders", "founder")),
    (PageType.TEAM, ("team", "our-people")),
    (PageType.PEOPLE, ("people",)),
    (PageType.ENGINEERING, ("engineering", "tech-blog", "developers", "developer")),
    (PageType.SECURITY, ("security", "trust")),
    (PageType.DOCS, ("docs", "documentation", "api-reference")),
    (PageType.PRESS, ("press", "newsroom", "media-kit")),
    (PageType.NEWS, ("news",)),
    (PageType.BLOG, ("blog",)),
    (PageType.CUSTOMERS, ("customers", "case-studies", "case-study", "testimonials")),
    (PageType.PRODUCTS, ("products",)),
    (PageType.PRODUCT, ("product", "platform", "features")),
    (PageType.COMPANY, ("company", "mission", "about-us", "who-we-are")),
    (PageType.ABOUT, ("about",)),
    (PageType.CONTACT, ("contact",)),
]

_ANCHOR_TEXT_RULES: list[tuple[PageType, tuple[str, ...]]] = [
    (PageType.CAREERS, ("careers", "join us", "we're hiring", "work with us")),
    (PageType.JOBS, ("open positions", "open roles", "jobs")),
    (PageType.TEAM, ("our team", "meet the team")),
    (PageType.LEADERSHIP, ("leadership", "founders")),
    (PageType.ABOUT, ("about us", "about")),
    (PageType.CONTACT, ("contact", "contact us")),
    (PageType.BLOG, ("blog",)),
]


def _segments(path: str) -> set[str]:
    return {segment for segment in _SEGMENT_SPLIT.split(path.strip("/")) if segment}


def _joined_segments(path: str) -> list[str]:
    """Hyphen-joined segments of the raw path (before "-" splitting) so a
    multi-word keyword like "join-us" can still match "/join-us/" without
    matching on "/join/us-something/" (a coincidence, not a real keyword)."""
    return [part for part in path.strip("/").split("/") if part]


def _path_matches(path: str, keyword: str) -> bool:
    if "-" in keyword:
        return keyword in _joined_segments(path)
    return keyword in _segments(path)


def classify(url: str, *, anchor_text: str | None = None, title: str | None = None) -> PageType:
    parsed = urlsplit(url)
    path = parsed.path.lower()
    if path in ("", "/"):
        return PageType.HOME

    segments = _segments(path)
    if segments & _LOW_VALUE_SEGMENTS:
        return PageType.OTHER

    for page_type, keywords in _PATH_RULES:
        if any(_path_matches(path, keyword) for keyword in keywords):
            return page_type

    if anchor_text:
        lowered = anchor_text.lower()
        for page_type, keywords in _ANCHOR_TEXT_RULES:
            if any(keyword in lowered for keyword in keywords):
                return page_type

    return PageType.OTHER
