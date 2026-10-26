"""When to poll a Hacker News hiring thread (DESIGN.md section 19). Pure:
the intake job asks `next_poll` with the database clock and the thread's
stored state, and does nothing when it answers None."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from app.domain.signal_policy import HnIntakePolicy


class PollKind(StrEnum):
    NEW_POSTS = "new_posts"  # only ids not read before
    # Every id once more after the thread closes: late edits, deletions,
    # and a second try for matches that could not be decided.
    FINAL = "final"


@dataclass(frozen=True)
class ThreadState:
    thread_id: int
    month: date
    posted_at: datetime
    seen_item_ids: frozenset[int]
    last_poll_started_at: datetime | None
    final_pass_at: datetime | None


def next_poll(state: ThreadState, now: datetime, policy: HnIntakePolicy) -> PollKind | None:
    if state.final_pass_at is not None:
        return None
    age = now - state.posted_at
    if age >= policy.close_after:
        return PollKind.FINAL
    if state.last_poll_started_at is None:
        return PollKind.NEW_POSTS
    interval = policy.early_interval if age < policy.early_period else policy.late_interval
    due = state.last_poll_started_at + interval - policy.poll_tolerance
    return PollKind.NEW_POSTS if now >= due else None


def ids_to_read(kind: PollKind, thread_ids: Iterable[int], seen: frozenset[int]) -> list[int]:
    """The thread's post ids a poll reads, in the thread's order."""
    if kind is PollKind.FINAL:
        return list(thread_ids)
    return [item_id for item_id in thread_ids if item_id not in seen]
