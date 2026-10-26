"""Currency rules (app/domain/signal_freshness.py): old, undated, unchecked
or invalidated signals must never come out current. `NOW` is fixed so every
boundary is exact: the funding window (180 d) starts on 2026-04-23."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from app.domain.signal_freshness import (
    CurrencyBlocker,
    CurrencyInput,
    Freshness,
    FreshnessPolicy,
    assess_currency,
)
from app.domain.signal_lifecycle import SignalLifecycleStatus
from app.domain.signals import (
    DatePrecision,
    EventDate,
    EventDateBasis,
    EvidenceCheck,
    SignalType,
)
from tests.signal_helpers import day_event, published

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
FUNDING_WINDOW_START = date(2026, 4, 23)


def _input(**overrides) -> CurrencyInput:
    values = {
        "signal_type": SignalType.FUNDING,
        "lifecycle_status": SignalLifecycleStatus.ACTIVE,
        "evidence_check": EvidenceCheck.EXCERPT_IN_FETCHED_PAGE,
        "event_date": None,
        "published_at": None,
    }
    values.update(overrides)
    return CurrencyInput(**values)


def _month(year: int, month: int) -> EventDate:
    return EventDate(
        date(year, month, 1), DatePrecision.MONTH, EventDateBasis.EXPLICIT_IN_TEXT, "in that month"
    )


def _assess(**overrides):
    return assess_currency(_input(**overrides), now=NOW)


def test_dated_event_inside_the_window_is_current():
    result = _assess(event_date=day_event(date(2026, 9, 1)))
    assert result.freshness is Freshness.CURRENT
    assert result.is_current is True
    assert result.blockers == ()
    assert result.window_start == FUNDING_WINDOW_START


def test_window_start_is_inclusive():
    assert _assess(event_date=day_event(FUNDING_WINDOW_START)).freshness is Freshness.CURRENT
    day_before = FUNDING_WINDOW_START - timedelta(days=1)
    assert _assess(event_date=day_event(day_before)).freshness is Freshness.STALE


@pytest.mark.parametrize(
    ("event", "freshness"),
    [
        (_month(2026, 5), Freshness.CURRENT),  # all of May is inside
        (_month(2026, 4), Freshness.WINDOW_BOUNDARY_UNCERTAIN),  # April straddles 04-23
        (_month(2026, 3), Freshness.STALE),
        (
            EventDate(
                date(2026, 1, 1), DatePrecision.YEAR, EventDateBasis.EXPLICIT_IN_TEXT, "2026"
            ),
            Freshness.WINDOW_BOUNDARY_UNCERTAIN,
        ),
        (
            EventDate(
                date(2025, 1, 1), DatePrecision.YEAR, EventDateBasis.EXPLICIT_IN_TEXT, "2025"
            ),
            Freshness.STALE,
        ),
    ],
)
def test_coarse_dates_are_current_only_if_the_earliest_day_is_inside(event, freshness):
    result = _assess(event_date=event)
    assert result.freshness is freshness
    assert result.is_current is (freshness is Freshness.CURRENT)


def test_event_after_now_is_future_dated():
    assert _assess(event_date=day_event(date(2026, 10, 22))).freshness is Freshness.FUTURE_DATED


def test_event_within_clock_skew_of_now_is_not_future():
    assert _assess(event_date=day_event(date(2026, 10, 21))).freshness is Freshness.CURRENT


def test_event_dated_after_publication_is_an_unconfirmed_plan():
    result = _assess(
        event_date=day_event(date(2026, 10, 1)), published_at=published(date(2026, 9, 1))
    )
    assert result.freshness is Freshness.SCHEDULED
    assert result.is_current is False


def test_recent_publication_without_event_date_is_not_current():
    """The central rule: a publication date is never an event date."""
    result = _assess(published_at=published(date(2026, 10, 19)))
    assert result.freshness is Freshness.RECENCY_UNCONFIRMED
    assert result.is_current is False
    assert result.blockers == (CurrencyBlocker.NOT_WITHIN_WINDOW,)


def test_old_publication_without_event_date_is_stale():
    assert _assess(published_at=published(date(2025, 1, 1))).freshness is Freshness.STALE


def test_no_dates_at_all_is_undated():
    result = _assess()
    assert result.freshness is Freshness.UNDATED
    assert result.is_current is False


def test_publication_date_in_the_future_is_ignored_not_trusted():
    assert _assess(published_at=published(date(2027, 1, 1))).freshness is Freshness.UNDATED


def test_invalidated_signal_is_never_current():
    result = _assess(
        event_date=day_event(date(2026, 9, 1)),
        lifecycle_status=SignalLifecycleStatus.INVALIDATED,
    )
    assert result.freshness is Freshness.CURRENT
    assert result.is_current is False
    assert result.blockers == (CurrencyBlocker.INVALIDATED,)


def test_metadata_only_evidence_is_not_current_by_default():
    result = _assess(
        event_date=day_event(date(2026, 9, 1)),
        evidence_check=EvidenceCheck.PROVIDER_METADATA_ONLY,
    )
    assert result.is_current is False
    assert result.blockers == (CurrencyBlocker.EVIDENCE_NOT_CHECKED,)


def test_reader_may_explicitly_allow_metadata_only_evidence():
    result = assess_currency(
        _input(
            event_date=day_event(date(2026, 9, 1)),
            evidence_check=EvidenceCheck.PROVIDER_METADATA_ONLY,
        ),
        now=NOW,
        policy=FreshnessPolicy(allow_metadata_only_evidence=True),
    )
    assert result.is_current is True


def test_every_blocker_is_reported():
    result = _assess(
        lifecycle_status=SignalLifecycleStatus.INVALIDATED,
        evidence_check=EvidenceCheck.PROVIDER_METADATA_ONLY,
    )
    assert set(result.blockers) == set(CurrencyBlocker)


def test_windows_differ_by_type():
    hundred_days_ago = day_event((NOW - timedelta(days=100)).date())
    hiring = _assess(signal_type=SignalType.HIRING_ANNOUNCEMENT, event_date=hundred_days_ago)
    acquisition = _assess(signal_type=SignalType.ACQUISITION, event_date=hundred_days_ago)
    assert hiring.freshness is Freshness.STALE
    assert acquisition.freshness is Freshness.CURRENT


def test_now_in_another_time_zone_is_read_as_utc():
    # 2026-10-21 05:00 at +14:00 is 2026-10-20 15:00 UTC.
    east = datetime(2026, 10, 21, 5, 0, tzinfo=timezone(timedelta(hours=14)))
    result = assess_currency(_input(event_date=day_event(FUNDING_WINDOW_START)), now=east)
    assert result.window_start == FUNDING_WINDOW_START
    assert result.freshness is Freshness.CURRENT


def test_naive_now_is_rejected():
    with pytest.raises(ValueError):
        assess_currency(_input(), now=datetime(2026, 10, 20))


def test_policy_needs_a_window_for_every_type():
    with pytest.raises(ValueError):
        FreshnessPolicy(windows={SignalType.FUNDING: timedelta(days=1)})


def test_policy_windows_must_be_positive():
    windows = dict.fromkeys(SignalType, timedelta(days=30))
    windows[SignalType.LAYOFF] = timedelta(0)
    with pytest.raises(ValueError):
        FreshnessPolicy(windows=windows)


def test_every_type_has_a_default_window():
    assert set(FreshnessPolicy().windows) == set(SignalType)


# --- a window by how the event is dated ------------------------------------------------

HN_WINDOW_START = date(2026, 9, 5)  # 45 days before NOW


def _thread_month(year: int, month: int) -> EventDate:
    return EventDate(
        date(year, month, 1),
        DatePrecision.MONTH,
        EventDateBasis.THREAD_MONTH,
        f"Ask HN: Who is hiring? (month {month} {year})",
    )


def test_a_thread_months_hiring_post_is_current_for_45_days_from_the_month():
    october = _assess(
        signal_type=SignalType.HIRING_ANNOUNCEMENT, event_date=_thread_month(2026, 10)
    )
    assert (october.freshness, october.is_current) == (Freshness.CURRENT, True)
    assert (october.window, october.window_start) == (timedelta(days=45), HN_WINDOW_START)

    september = _assess(
        signal_type=SignalType.HIRING_ANNOUNCEMENT, event_date=_thread_month(2026, 9)
    )
    assert september.freshness is Freshness.WINDOW_BOUNDARY_UNCERTAIN
    assert september.is_current is False


def test_the_same_month_stated_in_text_keeps_the_types_window():
    stated = _assess(signal_type=SignalType.HIRING_ANNOUNCEMENT, event_date=_month(2026, 8))
    assert stated.window == timedelta(days=90)
    assert stated.is_current is True  # 2026-08-01 is inside 90 days, not inside 45


def test_window_for_prefers_the_basis():
    policy = FreshnessPolicy()
    hiring = SignalType.HIRING_ANNOUNCEMENT
    assert policy.window_for(hiring, EventDateBasis.THREAD_MONTH) == timedelta(days=45)
    assert policy.window_for(hiring, EventDateBasis.EXPLICIT_IN_TEXT) == timedelta(days=90)
    assert policy.window_for(hiring, None) == timedelta(days=90)


def test_basis_windows_must_be_positive():
    with pytest.raises(ValueError):
        FreshnessPolicy(basis_windows={EventDateBasis.THREAD_MONTH: timedelta(0)})


def test_a_thread_month_is_month_precise():
    with pytest.raises(ValueError):
        EventDate(date(2026, 10, 1), DatePrecision.DAY, EventDateBasis.THREAD_MONTH, "x")
