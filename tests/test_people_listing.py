"""Listing status derived from sightings and absences (DESIGN.md 7A): two
complete-revision absences at least a day apart, after the last sighting
on that page, and the answer depends on observation times only."""

from __future__ import annotations

import itertools
import random
from datetime import datetime, timedelta

import pytest

from app.domain.people import ListingStatus, PeopleInvariantError
from app.domain.people_listing import Absence, ListingPolicy, Sighting, listing_status
from tests.people_helpers import NOW

TEAM = "https://acme.com/team"
ABOUT = "https://acme.com/about"
DAY = timedelta(days=1)


def seen(page: str, at: datetime) -> Sighting:
    return Sighting(page, at)


def gone(page: str, at: datetime, complete: bool = True) -> Absence:
    return Absence(page, at, complete)


def test_no_sightings_is_unknown():
    assert listing_status([], [gone(TEAM, NOW)]) is ListingStatus.UNKNOWN


def test_sighted_and_no_absence_is_listed():
    assert listing_status([seen(TEAM, NOW)], []) is ListingStatus.LISTED


def test_two_complete_absences_a_day_apart_after_last_sighting():
    absences = [gone(TEAM, NOW + DAY), gone(TEAM, NOW + 2 * DAY)]
    assert listing_status([seen(TEAM, NOW)], absences) is ListingStatus.NO_LONGER_LISTED


def test_one_absence_is_not_enough():
    assert listing_status([seen(TEAM, NOW)], [gone(TEAM, NOW + DAY)]) is ListingStatus.LISTED


def test_absences_closer_than_a_day_do_not_count():
    absences = [gone(TEAM, NOW + DAY), gone(TEAM, NOW + DAY + timedelta(hours=23, minutes=59))]
    assert listing_status([seen(TEAM, NOW)], absences) is ListingStatus.LISTED


def test_exactly_a_day_apart_counts():
    absences = [gone(TEAM, NOW + DAY), gone(TEAM, NOW + 2 * DAY)]
    assert listing_status([seen(TEAM, NOW)], absences) is ListingStatus.NO_LONGER_LISTED


def test_incomplete_revisions_never_count():
    absences = [gone(TEAM, NOW + DAY, complete=False), gone(TEAM, NOW + 3 * DAY, complete=False)]
    assert listing_status([seen(TEAM, NOW)], absences) is ListingStatus.LISTED


def test_stale_absences_before_last_sighting_never_count():
    absences = [gone(TEAM, NOW - 3 * DAY), gone(TEAM, NOW - DAY)]
    assert listing_status([seen(TEAM, NOW)], absences) is ListingStatus.LISTED


def test_a_later_sighting_relists():
    absences = [gone(TEAM, NOW + DAY), gone(TEAM, NOW + 2 * DAY)]
    sightings = [seen(TEAM, NOW), seen(TEAM, NOW + 3 * DAY)]
    assert listing_status(sightings, absences) is ListingStatus.LISTED


def test_listed_while_any_page_still_lists():
    absences = [gone(TEAM, NOW + DAY), gone(TEAM, NOW + 2 * DAY)]
    sightings = [seen(TEAM, NOW), seen(ABOUT, NOW)]
    assert listing_status(sightings, absences) is ListingStatus.LISTED
    absences += [gone(ABOUT, NOW + DAY), gone(ABOUT, NOW + 2 * DAY)]
    assert listing_status(sightings, absences) is ListingStatus.NO_LONGER_LISTED


def test_absence_from_a_page_that_never_listed_them_says_nothing():
    absences = [gone(ABOUT, NOW + DAY), gone(ABOUT, NOW + 2 * DAY)]
    assert listing_status([seen(TEAM, NOW)], absences) is ListingStatus.LISTED


def test_order_independence_over_all_permutations():
    sightings = [seen(TEAM, NOW), seen(TEAM, NOW + 4 * DAY), seen(ABOUT, NOW)]
    absences = [
        gone(TEAM, NOW + DAY),
        gone(TEAM, NOW + 2 * DAY),
        gone(ABOUT, NOW + DAY),
        gone(ABOUT, NOW + 3 * DAY, complete=False),
    ]
    expected = listing_status(sightings, absences)
    for s_order in itertools.permutations(sightings):
        for a_order in itertools.permutations(absences):
            assert listing_status(s_order, a_order) is expected


def test_randomized_against_a_brute_force_reference():
    rng = random.Random(21)
    policy = ListingPolicy()
    for _ in range(500):
        sightings = [seen(TEAM, NOW + timedelta(hours=rng.randint(0, 200))) for _ in range(3)]
        absences = [
            gone(TEAM, NOW + timedelta(hours=rng.randint(0, 200)), rng.random() < 0.7)
            for _ in range(rng.randint(0, 5))
        ]
        last = max(s.observed_at for s in sightings)
        counted = [a.observed_at for a in absences if a.revision_complete and a.observed_at > last]
        gone_for_good = any(
            abs(x - y) >= policy.min_absence_spacing for x in counted for y in counted
        )
        expected = ListingStatus.NO_LONGER_LISTED if gone_for_good else ListingStatus.LISTED
        assert listing_status(sightings, absences, policy=policy) is expected


def test_naive_times_are_refused():
    with pytest.raises(PeopleInvariantError):
        listing_status([seen(TEAM, datetime(2026, 1, 1))], [])
