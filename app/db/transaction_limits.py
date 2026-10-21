"""Transaction-local wait limits and the database clock, for persistence
paths that must not hang on a lock and must order events by one clock.

Same semantics as app/db/job_ingest.py's private _bound_waits/_clamp
helpers (left untouched there - ATS ingestion is not modified by PR #7):
set_config(..., is_local=true) is SET LOCAL with bind parameters, so the
limits end with the transaction and a pooled connection never carries them
into someone else's work."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Interval, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.job_board import PersistencePolicy


async def bound_waits(db: AsyncSession, persistence: PersistencePolicy) -> None:
    for setting, value in (
        ("lock_timeout", persistence.lock_timeout),
        ("statement_timeout", persistence.statement_timeout),
    ):
        await db.execute(
            select(func.set_config(setting, f"{int(value.total_seconds() * 1000)}ms", True))
        )


async def db_clock(db: AsyncSession) -> datetime:
    """clock_timestamp(), not now(): the real current time even inside a
    long-lived transaction."""
    value: datetime = await db.scalar(select(func.clock_timestamp()))  # type: ignore[assignment]
    return value


def positive_interval(value: timedelta) -> Any:
    """A bound interval for `clock_timestamp() + ...` expressions."""
    if value <= timedelta(0):
        raise ValueError("a claim or lease duration must be positive")
    return literal(value, Interval())
