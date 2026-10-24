"""Read-time currency (DESIGN.md 7A) and its consistency with retention
(8.3): nothing purgeable can ever read as current."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.domain.people import ChannelSubject, Currency, ListingStatus, PeopleInvariantError
from app.domain.people_currency import (
    CLOCK_SKEW,
    DEFAULT_CURRENCY_POLICY,
    CurrencyBlocker,
    CurrencyPolicy,
    RoleDates,
    assess_affiliation,
    assess_channel,
    assess_roles,
)
from app.domain.people_retention import RetentionPolicy, observation_expired
from tests.people_helpers import NOW

DAY = timedelta(days=1)


def affiliation(listing=ListingStatus.LISTED, age=timedelta(0)):
    return assess_affiliation(listing=listing, last_observed_at=NOW - age, now=NOW)


def test_listed_and_recent_affiliation_is_current():
    result = affiliation()
    assert result.is_current
    assert result.blockers == ()


@pytest.mark.parametrize(
    ("age", "current"),
    [(90 * DAY, True), (90 * DAY + timedelta(microseconds=1), False)],
)
def test_affiliation_window_boundary(age, current):
    assert affiliation(age=age).is_current is current


def test_not_listed_and_unknown_listing_block_currency():
    result = affiliation(ListingStatus.NO_LONGER_LISTED)
    assert result.currency is Currency.NO_LONGER_LISTED
    assert CurrencyBlocker.NOT_LISTED in result.blockers
    unknown = affiliation(ListingStatus.UNKNOWN)
    assert unknown.currency is Currency.STALE
    assert CurrencyBlocker.LISTING_UNKNOWN in unknown.blockers


def test_every_blocker_is_reported():
    result = affiliation(ListingStatus.NO_LONGER_LISTED, age=200 * DAY)
    assert set(result.blockers) == {CurrencyBlocker.NOT_LISTED, CurrencyBlocker.OUTSIDE_WINDOW}


def test_future_observation_is_not_current_but_small_skew_is_tolerated():
    ahead = assess_affiliation(
        listing=ListingStatus.LISTED, last_observed_at=NOW + CLOCK_SKEW * 2, now=NOW
    )
    assert CurrencyBlocker.FUTURE_OBSERVATION in ahead.blockers
    slight = assess_affiliation(
        listing=ListingStatus.LISTED, last_observed_at=NOW + CLOCK_SKEW, now=NOW
    )
    assert slight.is_current


def test_latest_role_is_current_older_is_superseded():
    roles = [RoleDates("a" * 64, NOW - 30 * DAY), RoleDates("b" * 64, NOW - DAY)]
    results = assess_roles(affiliation=affiliation(), roles=roles, now=NOW)
    assert results["b" * 64].is_current
    assert results["a" * 64].currency is Currency.SUPERSEDED


def test_tied_roles_are_both_current_and_flagged():
    roles = [RoleDates("a" * 64, NOW), RoleDates("b" * 64, NOW)]
    results = assess_roles(affiliation=affiliation(), roles=roles, now=NOW)
    assert all(result.is_current and result.title_conflict for result in results.values())


def test_role_of_non_current_affiliation_is_not_current():
    results = assess_roles(
        affiliation=affiliation(ListingStatus.NO_LONGER_LISTED),
        roles=[RoleDates("a" * 64, NOW)],
        now=NOW,
    )
    assert CurrencyBlocker.AFFILIATION_NOT_CURRENT in results["a" * 64].blockers
    assert not results["a" * 64].is_current


def test_channel_window_is_60_days():
    fresh = assess_channel(
        subject=ChannelSubject.PERSON,
        last_observed_at=NOW - 60 * DAY,
        now=NOW,
        listing=ListingStatus.LISTED,
    )
    old = assess_channel(
        subject=ChannelSubject.PERSON,
        last_observed_at=NOW - 61 * DAY,
        now=NOW,
        listing=ListingStatus.LISTED,
    )
    assert fresh.is_current and not old.is_current


def test_person_channel_needs_listing_and_follows_it():
    with pytest.raises(PeopleInvariantError):
        assess_channel(subject=ChannelSubject.PERSON, last_observed_at=NOW, now=NOW)
    result = assess_channel(
        subject=ChannelSubject.PERSON,
        last_observed_at=NOW,
        now=NOW,
        listing=ListingStatus.NO_LONGER_LISTED,
    )
    assert not result.is_current
    company = assess_channel(subject=ChannelSubject.COMPANY, last_observed_at=NOW, now=NOW)
    assert company.is_current


def test_currency_windows_never_exceed_retention():
    with pytest.raises(ValueError, match="retention"):
        CurrencyPolicy(affiliation_window=91 * DAY)
    with pytest.raises(ValueError, match="retention"):
        CurrencyPolicy(
            channel_window=30 * DAY, retention=RetentionPolicy(observation_retention=29 * DAY)
        )


def test_nothing_purgeable_is_ever_current():
    policy = DEFAULT_CURRENCY_POLICY
    for hours in range(0, 24 * 120, 7):
        age = timedelta(hours=hours)
        current = affiliation(age=age).is_current
        if current:
            assert not observation_expired(NOW - age, NOW, policy=policy.retention)


def test_naive_times_are_refused():
    with pytest.raises(PeopleInvariantError):
        assess_affiliation(
            listing=ListingStatus.LISTED, last_observed_at=NOW.replace(tzinfo=None), now=NOW
        )
