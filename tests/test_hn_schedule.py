"""When a hiring thread is polled (app/domain/hn_schedule.py). Pure."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from app.domain.hn_schedule import PollKind, ThreadState, ids_to_read, next_poll
from app.domain.signal_policy import DEFAULT_HN_POLICY, HnIntakePolicy

POSTED = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
POLICY = DEFAULT_HN_POLICY


def state(**overrides) -> ThreadState:
    values = {
        "thread_id": 100,
        "month": date(2026, 10, 1),
        "posted_at": POSTED,
        "seen_item_ids": frozenset(),
        "last_poll_started_at": None,
        "final_pass_at": None,
    }
    values.update(overrides)
    return ThreadState(**values)


def at(days: float = 0, hours: float = 0, minutes: float = 0) -> datetime:
    return POSTED + timedelta(days=days, hours=hours, minutes=minutes)


def test_a_thread_never_polled_is_polled_at_once():
    assert next_poll(state(), at(minutes=20), POLICY) is PollKind.NEW_POSTS


@pytest.mark.parametrize(
    ("last", "now", "expected"),
    [
        # Days 0-2: every 3 hours, with 15 minutes' tolerance.
        (at(hours=1), at(hours=3), None),
        (at(hours=1), at(hours=3, minutes=45), PollKind.NEW_POSTS),
        (at(hours=1, minutes=2), at(hours=4), PollKind.NEW_POSTS),
        # Days 3-14: daily.
        (at(days=3), at(days=3, hours=6), None),
        (at(days=3), at(days=3, hours=23, minutes=50), PollKind.NEW_POSTS),
        (at(days=12), at(days=13), PollKind.NEW_POSTS),
    ],
)
def test_new_posts_are_polled_on_the_schedule(last, now, expected):
    assert next_poll(state(last_poll_started_at=last), now, POLICY) is expected


def test_the_final_pass_comes_when_the_thread_closes_however_recent_the_last_poll():
    recent = state(last_poll_started_at=at(days=13, hours=23, minutes=59))
    assert next_poll(recent, at(days=13, hours=23, minutes=59), POLICY) is None
    assert next_poll(recent, at(days=14), POLICY) is PollKind.FINAL
    assert next_poll(state(), at(days=40), POLICY) is PollKind.FINAL


def test_a_closed_thread_is_never_polled_again():
    closed = state(final_pass_at=at(days=14, hours=1))
    assert next_poll(closed, at(days=20), POLICY) is None


def test_new_posts_skip_what_was_read_and_the_final_pass_reads_everything():
    assert ids_to_read(PollKind.NEW_POSTS, [5, 4, 3, 2], frozenset({4, 2})) == [5, 3]
    assert ids_to_read(PollKind.FINAL, [5, 4, 3, 2], frozenset({4, 2})) == [5, 4, 3, 2]


@pytest.mark.parametrize(
    "fields",
    [
        {"early_period": timedelta(days=15)},
        {"early_period": timedelta(0)},
        {"poll_tolerance": timedelta(hours=3)},
        {"early_interval": timedelta(days=2)},
        {"match_max_requests": 0},
        {"record_concurrency": 0},
        {"match_deadline_seconds": 0},
    ],
)
def test_an_inconsistent_schedule_is_refused(fields):
    with pytest.raises(ValueError):
        replace(HnIntakePolicy(), **fields)
