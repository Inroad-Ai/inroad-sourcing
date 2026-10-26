"""Hacker News hiring-thread progress (DESIGN.md section 19). Runs inside the
caller's transaction and never commits. Only one intake runs at a time (the
cron's fixed job id), so rows are updated in place without fencing; every
write is still safe to repeat."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, cast, distinct, func, select, update
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.hn_schedule import PollKind, ThreadState
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signals import SignalFailureCode
from app.models.hn_hiring_thread import HnHiringThread as Thread


async def open_thread(db: AsyncSession) -> ThreadState | None:
    """The newest thread whose final pass has not happened, if any."""
    row = (
        await db.execute(
            select(Thread)
            .where(Thread.final_pass_at.is_(None))
            .order_by(Thread.month.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return _state(row) if row is not None else None


async def adopt(db: AsyncSession, *, thread_id: int, month: date, posted_at: datetime) -> bool:
    """Start tracking a thread. False when it, or another thread for its
    month, is already tracked."""
    inserted = await db.scalar(
        insert(Thread)
        .values(thread_id=thread_id, month=month, posted_at=posted_at)
        .on_conflict_do_nothing()
        .returning(Thread.thread_id)
    )
    return inserted is not None


async def start_poll(db: AsyncSession, *, thread_id: int, kind: PollKind, now: datetime) -> None:
    """Recorded before the poll's work, so the schedule counts from it even
    if the poll dies."""
    await db.execute(
        update(Thread)
        .where(Thread.thread_id == thread_id)
        .values(
            last_poll_kind=kind.value,
            last_poll_started_at=now,
            last_poll_outcome=None,
            last_failure_code=None,
            updated_at=func.clock_timestamp(),
        )
    )


async def finish_poll(
    db: AsyncSession,
    *,
    thread_id: int,
    outcome: ProviderOutcome,
    failure_code: SignalFailureCode | None,
    seen: Iterable[int],
    closed_at: datetime | None,
) -> None:
    """Record the outcome, add `seen` to the ids already read, and close the
    thread when `closed_at` is given."""
    new_ids = sorted(set(seen))
    values: dict[str, Any] = {
        "last_poll_outcome": outcome.value,
        "last_failure_code": failure_code.value if failure_code else None,
        "updated_at": func.clock_timestamp(),
    }
    if new_ids:
        ids = func.unnest(
            Thread.seen_item_ids.concat(cast(new_ids, ARRAY(BigInteger)))
        ).column_valued("id")
        values["seen_item_ids"] = select(func.array_agg(distinct(ids))).scalar_subquery()
    if closed_at is not None:
        values["final_pass_at"] = closed_at
    await db.execute(update(Thread).where(Thread.thread_id == thread_id).values(**values))


async def feed_coverage(db: AsyncSession) -> Any | None:
    """The feed's collection state for coverage, across threads: its latest
    poll (when, how it went), the latest poll that read anything, and the
    latest closed thread. None until a poll has started."""
    latest = (
        select(Thread.last_poll_started_at, Thread.last_poll_outcome, Thread.last_failure_code)
        .where(Thread.last_poll_started_at.is_not(None))
        .order_by(Thread.last_poll_started_at.desc())
        .limit(1)
        .subquery()
    )
    read_something = Thread.last_poll_outcome.in_(
        (ProviderOutcome.SUCCEEDED.value, ProviderOutcome.PARTIAL.value)
    )
    row = (
        await db.execute(
            select(
                latest.c.last_poll_started_at.label("last_attempt_at"),
                latest.c.last_poll_outcome.label("last_attempt_outcome"),
                latest.c.last_failure_code,
                select(func.max(Thread.last_poll_started_at))
                .where(read_something)
                .scalar_subquery()
                .label("last_usable_at"),
                select(func.max(Thread.final_pass_at)).scalar_subquery().label("last_complete_at"),
            )
        )
    ).one_or_none()
    return row


def _state(row: Thread) -> ThreadState:
    return ThreadState(
        thread_id=row.thread_id,
        month=row.month,
        posted_at=row.posted_at,
        seen_item_ids=frozenset(row.seen_item_ids),
        last_poll_started_at=row.last_poll_started_at,
        final_pass_at=row.final_pass_at,
    )
