"""Placing companies into problems, checked by code: companies in equals
companies out, every slug stays the same from one day to the next, and a
problem of fewer than 3 companies goes to "Other problems". Pure."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from app.pipelines.industry_explore.schemas.answers import ProblemsAnswer
from app.pipelines.industry_explore.schemas.package import (
    Approach,
    Company,
    Problem,
    SoftwareRole,
)
from app.pipelines.industry_explore.shared.text import clip, slugify, unique_slug

UNKNOWN_SLUG = "not-known-yet"
UNKNOWN_TITLE = "Problem not known yet"
UNKNOWN_SUMMARY = "What these companies solve is not clear from what they say about themselves."


@dataclass
class Group:
    slug: str
    title: str
    summary: str
    # approach slug -> name
    approaches: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Place:
    problem: str
    approach: str | None


class Registry:
    """Known problems and where each company sits. Starts from yesterday's
    package, so a problem and its ways keep their slugs."""

    def __init__(self, previous: Sequence[Problem]) -> None:
        self.groups: dict[str, Group] = {}
        self.places: dict[str, Place] = {}
        for problem in previous:
            if problem.slug == UNKNOWN_SLUG:
                # Asked already: asked again only when its line changes.
                for domain in problem.domains:
                    self.places[domain] = Place(UNKNOWN_SLUG, None)
                continue
            group = Group(problem.slug, problem.title, problem.summary)
            for approach in problem.approaches:
                group.approaches[approach.slug] = approach.name
                for domain in approach.domains:
                    self.places[domain] = Place(problem.slug, approach.slug)
            for domain in problem.domains:
                self.places.setdefault(domain, Place(problem.slug, None))
            self.groups[problem.slug] = group

    def prompt_lines(self) -> list[tuple[str, str, list[str]]]:
        return [(g.slug, g.title, list(g.approaches.values())) for g in self.groups.values()]

    def apply(self, answer: ProblemsAnswer, numbered: Mapping[int, str]) -> list[int]:
        """Places each numbered domain once. Returns the numbers that got no
        place, so the caller can ask again."""
        placed: set[int] = set()
        for problem in answer.problems:
            group = self._group(problem.existing_slug, problem.title, problem.summary)
            for way in problem.approaches:
                approach = self._approach(group, way.name)
                for number in way.numbers:
                    if number in numbered and number not in placed:
                        placed.add(number)
                        self.places[numbered[number]] = Place(group.slug, approach)
        for number in answer.unclear:
            if number in numbered and number not in placed:
                placed.add(number)
                self.places[numbered[number]] = Place(UNKNOWN_SLUG, None)
        return [n for n in numbered if n not in placed]

    def unknown(self, domains: Iterable[str]) -> None:
        for domain in domains:
            self.places[domain] = Place(UNKNOWN_SLUG, None)

    def _group(self, existing: str | None, title: str, summary: str) -> Group:
        if existing and existing in self.groups:
            return self.groups[existing]
        wanted = slugify(title)
        for group in self.groups.values():
            if group.slug == wanted or group.title.casefold() == title.strip().casefold():
                return group
        slug = unique_slug(title, set(self.groups) | {UNKNOWN_SLUG})
        group = Group(slug, clip(title, 80), clip(summary, 300))
        self.groups[slug] = group
        return group

    @staticmethod
    def _approach(group: Group, name: str) -> str | None:
        clean = clip(name, 60)
        if not clean:
            return None
        for slug, known in group.approaches.items():
            if known.casefold() == clean.casefold():
                return slug
        slug = unique_slug(clean, set(group.approaches))
        group.approaches[slug] = clean
        return slug


MAX_ROLE_CARDS = 8


def software_fit(members: Sequence[Company]) -> str | None:
    """A fixed sentence from hiring posts: the companies that posted the
    most software roles in 90 days. No model, so it never says more than the
    counts do."""
    hiring = sorted(
        (c for c in members if c.software_roles_90d > 0),
        key=lambda c: (-c.software_roles_90d, c.name),
    )
    if not hiring:
        return None
    total = sum(c.software_roles_90d for c in hiring)
    names = [c.name for c in hiring[:2]]
    who = " and ".join(names) if len(hiring) <= 2 else f"{', '.join(names)} and others"
    roles = "role" if total == 1 else "roles"
    return f"{who} posted {total} software {roles} in the last 90 days."


def software_roles(members: Sequence[Company]) -> list[SoftwareRole]:
    """The postings behind software_fit, newest first, one card per title
    and company."""
    posts = sorted(
        (p for c in members for p in c.software_posts),
        key=lambda p: (p.seen_on, p.title),
        reverse=True,
    )
    seen: set[tuple[str, str]] = set()
    cards: list[SoftwareRole] = []
    for post in posts:
        if (post.domain, post.title) in seen:
            continue
        seen.add((post.domain, post.title))
        cards.append(post)
        if len(cards) >= MAX_ROLE_CARDS:
            break
    return cards


def build(registry: Registry, companies: Sequence[Company], *, shared_min: int) -> list[Problem]:
    """Problems with every company in exactly one, biggest shared first, then
    other (rare) problems, then "not known yet". Raises when a company has
    no place: code counts, not the model."""
    by_problem: dict[str, list[Company]] = {}
    for company in companies:
        place = registry.places.get(company.domain)
        if place is None:
            raise ValueError("a company has no problem")
        by_problem.setdefault(place.problem, []).append(company)
        company.problem_slug = place.problem
        group = registry.groups.get(place.problem)
        company.approach = (
            group.approaches.get(place.approach) if group and place.approach else None
        )

    problems: list[Problem] = []
    for slug, members in by_problem.items():
        if slug == UNKNOWN_SLUG:
            continue
        group = registry.groups[slug]
        ways: dict[str, list[Company]] = {}
        for company in members:
            approach = registry.places[company.domain].approach
            if approach:
                ways.setdefault(approach, []).append(company)
        problems.append(
            Problem(
                slug=slug,
                title=group.title,
                summary=group.summary,
                kind="shared" if len(members) >= shared_min else "other",
                approaches=[
                    Approach(
                        slug=a,
                        name=group.approaches[a],
                        domains=sorted(c.domain for c in cs),
                        software_roles_90d=sum(c.software_roles_90d for c in cs),
                    )
                    for a, cs in sorted(ways.items(), key=lambda kv: -len(kv[1]))
                ],
                domains=sorted(c.domain for c in members),
                software_roles_90d=sum(c.software_roles_90d for c in members),
                software_fit=software_fit(members),
                software_roles=software_roles(members),
            )
        )
    problems.sort(key=lambda p: (p.kind != "shared", -len(p.domains), p.slug))
    unknown = by_problem.get(UNKNOWN_SLUG, [])
    if unknown:
        problems.append(
            Problem(
                slug=UNKNOWN_SLUG,
                title=UNKNOWN_TITLE,
                summary=UNKNOWN_SUMMARY,
                kind="unknown",
                approaches=[],
                domains=sorted(c.domain for c in unknown),
                software_roles_90d=sum(c.software_roles_90d for c in unknown),
            )
        )
    placed = sum(len(p.domains) for p in problems)
    if placed != len(companies) or len({d for p in problems for d in p.domains}) != placed:
        raise ValueError("companies in and companies out differ")
    return problems
