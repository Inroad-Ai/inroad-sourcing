"""Listing status, derived at read time from sightings and absences
(PR #8). Pure. See docs/people/DESIGN.md section 7A.

Nothing about a person's listing is stored as state, so there is no
transition to replay out of order: the answer is a function of
observation times only. A page stops listing a person only after two
absences from *complete* revisions, at least a day apart, both observed
after the person's last sighting on that page - the dual-absence rule of
PR #6 job closure and PR #7 source removal. Not listed is never
"departed"."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.domain.people import ListingStatus, PeopleInvariantError


@dataclass(frozen=True)
class Sighting:
    page_url: str
    observed_at: datetime


@dataclass(frozen=True)
class Absence:
    """A revision of a page that did not list the person."""

    page_url: str
    observed_at: datetime
    revision_complete: bool


@dataclass(frozen=True)
class ListingPolicy:
    min_absence_spacing: timedelta = timedelta(hours=24)

    def __post_init__(self) -> None:
        if self.min_absence_spacing <= timedelta(0):
            raise ValueError("min_absence_spacing must be positive")


DEFAULT_LISTING_POLICY = ListingPolicy()


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise PeopleInvariantError("listing times must be timezone-aware")
    return value


def page_still_lists(
    last_sighting: datetime, absences: Iterable[Absence], *, policy: ListingPolicy
) -> bool:
    counted = sorted(
        _aware(absence.observed_at)
        for absence in absences
        if absence.revision_complete and _aware(absence.observed_at) > last_sighting
    )
    # Two counted absences far enough apart exist iff the earliest and the
    # latest are: any pair's spread is at most theirs.
    return not (len(counted) >= 2 and counted[-1] - counted[0] >= policy.min_absence_spacing)


def listing_status(
    sightings: Iterable[Sighting],
    absences: Iterable[Absence],
    *,
    policy: ListingPolicy = DEFAULT_LISTING_POLICY,
) -> ListingStatus:
    last_seen: dict[str, datetime] = {}
    for sighting in sightings:
        observed = _aware(sighting.observed_at)
        if sighting.page_url not in last_seen or observed > last_seen[sighting.page_url]:
            last_seen[sighting.page_url] = observed
    if not last_seen:
        return ListingStatus.UNKNOWN

    by_page: dict[str, list[Absence]] = defaultdict(list)
    for absence in absences:
        # An absence from a page that never listed the person says nothing.
        if absence.page_url in last_seen:
            by_page[absence.page_url].append(absence)

    if any(
        page_still_lists(last, by_page.get(page, ()), policy=policy)
        for page, last in last_seen.items()
    ):
        return ListingStatus.LISTED
    return ListingStatus.NO_LONGER_LISTED
