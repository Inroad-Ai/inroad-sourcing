"""Which first-party pages are worth reading for people.
Pure.

A people-specific classifier rather than a change to the shared discovery
classifier (app/discovery/classifier.py), which the research pipeline
depends on: that one has no management, board or advisor categories, and
changing it would change research behaviour.

Matching is on whole path segments (or whole hyphenated phrases) and on
exact anchor-text phrases, never substrings - "teamwork-tips" is not a team
page, "/blog/our-team-offsite" is a blog post. A path through careers,
jobs, blog, news, press, customers, partners, investors or legal pages is
never a people page, whatever else it contains."""

from __future__ import annotations

import re
from enum import StrEnum
from urllib.parse import unquote, urlsplit


class PeoplePageKind(StrEnum):
    LEADERSHIP = "leadership"  # leadership, management, founders, executives
    BOARD = "board"
    ADVISORS = "advisors"
    TEAM = "team"
    ABOUT = "about"  # about / company pages: may list people, or link to them


# Lower is read first.
PRIORITY: dict[PeoplePageKind, int] = {
    PeoplePageKind.LEADERSHIP: 0,
    PeoplePageKind.BOARD: 1,
    PeoplePageKind.ADVISORS: 2,
    PeoplePageKind.TEAM: 3,
    PeoplePageKind.ABOUT: 4,
}

_PATH_KEYWORDS: tuple[tuple[PeoplePageKind, frozenset[str]], ...] = (
    (
        PeoplePageKind.LEADERSHIP,
        frozenset(
            {
                "leadership", "leadership-team", "management", "management-team",
                "executive-team", "executives", "founders", "our-founders", "founding-team",
                "senior-leadership-team", "senior-leadership", "our-leadership",
            }
        ),
    ),
    (PeoplePageKind.BOARD, frozenset({"board", "board-of-directors", "our-board", "governance"})),
    (
        PeoplePageKind.ADVISORS,
        frozenset({"advisors", "advisers", "advisory-board", "our-advisors", "advisory-council"}),
    ),
    (
        PeoplePageKind.TEAM,
        frozenset(
            {
                "team", "our-team", "the-team", "meet-the-team", "people", "our-people", "staff",
                "our-staff", "meet-the-staff", "meet-our-team", "meet-our-staff", "team-members",
                "dental-team", "clinical-team", "practice-team", "medical-team", "school-team",
                "our-dentists", "meet-the-dentists", "our-doctors", "meet-the-doctors",
                "our-partners-and-staff",
            }
        ),
    ),
    (PeoplePageKind.ABOUT, frozenset({"about", "about-us", "company", "who-we-are", "our-story"})),
)  # fmt: skip

_ANCHOR_PHRASES: tuple[tuple[PeoplePageKind, frozenset[str]], ...] = (
    (
        PeoplePageKind.LEADERSHIP,
        frozenset({"leadership", "our leadership", "leadership team", "management",
                   "management team", "executive team", "founders", "our founders"}),
    ),
    (PeoplePageKind.BOARD, frozenset({"board", "board of directors", "our board"})),
    (
        PeoplePageKind.ADVISORS,
        frozenset({"advisors", "advisers", "advisory board", "our advisors"}),
    ),
    (PeoplePageKind.TEAM, frozenset({"team", "our team", "the team", "meet the team", "people",
                                     "our people", "meet our team", "our staff", "meet the staff",
                                     "our dentists", "meet the dentists", "our doctors"})),
    (PeoplePageKind.ABOUT, frozenset({"about", "about us", "company", "who we are", "our story"})),
)  # fmt: skip

_NEVER = frozenset(
    {
        "careers", "career", "jobs", "job", "blog", "news", "press", "newsroom", "events",
        "customers", "customer-stories", "case-studies", "partners", "investors",
        "investor-relations", "legal", "privacy", "terms", "cookies", "login", "signup",
        "author", "authors", "tag", "tags", "category", "docs", "help", "support",
    }
)  # fmt: skip

_SPACES = re.compile(r"\s+")
# "/dental-team.html" is the page "dental-team".
_PAGE_FILE = re.compile(r"\.(html?|php|aspx?)$")


def _segments(url: str) -> list[str]:
    try:
        path = urlsplit(url).path
    except ValueError:
        return []
    return [_PAGE_FILE.sub("", unquote(segment).lower()) for segment in path.split("/") if segment]


def classify_people_page(url: str, *, anchor_text: str | None = None) -> PeoplePageKind | None:
    segments = _segments(url)
    if any(segment in _NEVER for segment in segments):
        return None
    for kind, words in _PATH_KEYWORDS:
        if any(segment in words for segment in segments):
            return kind
    if anchor_text:
        phrase = _SPACES.sub(" ", anchor_text).strip().lower()
        for kind, phrases in _ANCHOR_PHRASES:
            if phrase in phrases:
                return kind
    return None


def follows_links(kind: PeoplePageKind) -> bool:
    """Only about/company pages are read for links to more people pages
    (one hop); people pages themselves are read for people only."""
    return kind is PeoplePageKind.ABOUT
