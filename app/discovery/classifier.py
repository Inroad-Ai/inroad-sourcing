"""Deterministic PageType classification from URL path, subdomain, and
anchor text - no LLM, no ML, cheap and explainable. Unknown paths become
OTHER rather than being forced into a guess.

Path matching is segment-based (split on "/" and "-"), not raw substring,
so "peoples-trust" doesn't match the "people" keyword and
"app-developer-agreement" doesn't match "developer" - both are legal
boilerplate, not team or engineering pages, and a naive `"people" in path`
check would misclassify them.

Two rules run before the keywords, because a URL slug describes an article,
not the page's role on the site:

- Editorial sections (/blog/, /guides/, /resources/, /news/, /press/...) are
  classified as editorial whatever their slug says: /blog/bring-your-own-team
  is a blog post, not the team page, and /guides/atlas/starting-a-remote-company
  is a guide, not the company profile. The one exception is a section's own
  engineering channel (/blog/engineering/...), which is first-party technical
  writing. Editorial pages stay crawlable and recorded; they are just never
  taken for official company pages.
- Keywords never match inside a long article slug (four or more words):
  "top-solo-founder-traits" is not a founders page. Short official phrases
  ("about-us", "meet-the-team") still match."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.domain.website_discovery import PageType

_SEGMENT_SPLIT = re.compile(r"[/_-]+")

# Paths under these segments are legal/policy boilerplate regardless of
# what other keywords appear in them (e.g. /legal/developer-agreement is
# not an engineering page).
_LOW_VALUE_SEGMENTS = {"legal", "privacy", "terms", "cookies"}

# First path segment (after an optional locale) that marks an editorial
# section, and what it is. Matched on whole raw segments only.
_EDITORIAL_SECTIONS: dict[str, PageType] = {
    **dict.fromkeys(
        (
            "blog",
            "blogs",
            "guides",
            "guide",
            "resources",
            "articles",
            "article",
            "stories",
            "insights",
            "learn",
            "library",
            "podcast",
            "podcasts",
            "webinars",
            "ebooks",
            "whitepapers",
            "reports",
        ),
        PageType.BLOG,
    ),
    "news": PageType.NEWS,
    **dict.fromkeys(("press", "newsroom", "press-releases", "media"), PageType.PRESS),
}
# An editorial section's engineering channel: first-party technical writing.
_EDITORIAL_ENGINEERING_SEGMENTS = {"engineering"}
# Product documentation and help centres describe the product's features, not
# the company: /docs/default-team-pages is a feature guide, not the team page.
_REFERENCE_SECTIONS = {
    "docs",
    "documentation",
    "help",
    "support",
    "kb",
    "knowledge-base",
    "changelog",
}
_LOCALE = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2,4})?$")
# A raw segment with this many words or more is an article slug.
_SLUG_MIN_WORDS = 4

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
    """Single words of the path, leaving out the words of long article slugs."""
    words: set[str] = set()
    for raw in _joined_segments(path):
        parts = [part for part in _SEGMENT_SPLIT.split(raw) if part]
        if len(parts) < _SLUG_MIN_WORDS:
            words.update(parts)
    return words


def _all_words(path: str) -> set[str]:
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


def _first_section(path: str) -> str | None:
    raw = _joined_segments(path)
    if len(raw) > 1 and _LOCALE.match(raw[0]):
        raw = raw[1:]
    return raw[0] if raw else None


def editorial_type(url: str) -> PageType | None:
    """BLOG, NEWS or PRESS when the URL is inside an editorial section,
    else None. Shared with the extraction planner, which never routes an
    editorial URL to an extractor whatever its stored page type."""
    raw = _joined_segments(urlsplit(url).path.lower())
    if len(raw) > 1 and _LOCALE.match(raw[0]):
        raw = raw[1:]
    if not raw:
        return None
    return _EDITORIAL_SECTIONS.get(raw[0])


def classify(url: str, *, anchor_text: str | None = None, title: str | None = None) -> PageType:
    parsed = urlsplit(url)
    path = parsed.path.lower()
    if path in ("", "/"):
        return PageType.HOME

    if _all_words(path) & _LOW_VALUE_SEGMENTS:
        return PageType.OTHER

    if _first_section(path) in _REFERENCE_SECTIONS:
        return PageType.DOCS

    editorial = editorial_type(url)
    if editorial is not None:
        if set(_joined_segments(path)[1:]) & _EDITORIAL_ENGINEERING_SEGMENTS:
            return PageType.ENGINEERING
        return editorial

    for page_type, keywords in _PATH_RULES:
        if any(_path_matches(path, keyword) for keyword in keywords):
            return page_type

    if anchor_text:
        lowered = anchor_text.lower()
        for page_type, keywords in _ANCHOR_TEXT_RULES:
            if any(keyword in lowered for keyword in keywords):
                return page_type

    return PageType.OTHER
