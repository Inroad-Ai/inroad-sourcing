"""The shape of an industry Explore covers. The industries themselves are
rows in industry_definitions (db/definitions.py); none is named in code.

Hint words only choose which companies the sort step reads. They never decide
an industry on their own: "energy drinks" has the word "energy" and is not
climate tech, so the model reads every candidate and code checks its quote."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SubIndustry:
    slug: str
    name: str


@dataclass(frozen=True)
class Community:
    name: str
    url: str
    why_join: str


@dataclass(frozen=True)
class Course:
    title: str
    url: str


@dataclass(frozen=True)
class Industry:
    slug: str
    name: str
    blurb: str
    sub_industries: tuple[SubIndustry, ...]
    # Lowercase words or phrases matched on word boundaries against a
    # company's industry hint, tags and industries.
    hint_words: tuple[str, ...]
    open: bool = False
    # Asked for by a person, not a core one: sorted on its own.
    custom: bool = False
    # Reviewed by a person; an empty list hides its part of the page.
    communities: tuple[Community, ...] = ()
    # Asked for in one country or region: found only there.
    location: str | None = None
    courses: tuple[Course, ...] = ()

    def sub_slugs(self) -> frozenset[str]:
        return frozenset(sub.slug for sub in self.sub_industries)

    @property
    def label_scope(self) -> str:
        return self.slug if self.custom else CORE_SCOPE


CORE_SCOPE = "core"


def _subs(*pairs: tuple[str, str]) -> tuple[SubIndustry, ...]:
    return tuple(SubIndustry(slug, name) for slug, name in pairs)


PROVENANCE_HINTS = re.compile(
    r"horizon (2020|europe)|hiring in |arbetsf|domain$|companies & groups|^b2b$|^b2c$|scian \d+",
    re.IGNORECASE,
)


def hint_pattern(industry: Industry) -> str:
    """A Postgres case-insensitive regex for the hint words, on word
    boundaries (\\m and \\M), so "ai" never matches "paint"."""
    words = "|".join(re.escape(word) for word in sorted(industry.hint_words, key=len, reverse=True))
    return rf"\m({words})\M"


def hint_matches(industry: Industry, text: str) -> bool:
    """The same match in Python, for tests and for a row read back."""
    if not text or PROVENANCE_HINTS.search(text):
        return False
    words = "|".join(re.escape(word) for word in industry.hint_words)
    return re.search(rf"\b({words})\b", text, re.IGNORECASE) is not None
