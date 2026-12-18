"""Lists a person picks, per industry: communities worth joining (people tab)
and courses for "Go deeper" (primer). No source collects these, so they are
reviewed data, like the industry list. An empty list hides its part of the
page; nothing is ever filled with made-up names. Who picks the first lists
is still open (industry-explore LLD, open decisions)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Community:
    name: str
    url: str
    why_join: str


@dataclass(frozen=True)
class Course:
    title: str
    url: str


COMMUNITIES: dict[str, tuple[Community, ...]] = {}
COURSES: dict[str, tuple[Course, ...]] = {}


def communities(slug: str) -> tuple[Community, ...]:
    return COMMUNITIES.get(slug, ())


def courses(slug: str) -> tuple[Course, ...]:
    return COURSES.get(slug, ())
