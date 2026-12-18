"""Product-read persistence, the same claim model as db/customer_search.py:
per-caller idempotency, a claim that increments `attempt` and sets a lease
from the database clock, and writes that check the claim in the same
statement, so a worker that lost the read writes nothing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.transaction_limits import positive_interval
from app.models import ProductRead as Read
from app.pipelines.founder_customers.core.policy import (
    CUSTOMER_SEARCH_ERROR_MESSAGES,
    CustomerSearchErrorCode,
)


@dataclass(frozen=True)
class ReadClaim:
    read_id: UUID
    attempt: int
    website: str


async def get_for_caller(db: AsyncSession, *, caller_service: str, read_id: UUID) -> Read | None:
    return await db.scalar(
        select(Read).where(Read.id == read_id, Read.caller_service == caller_service)
    )


async def create_or_get_existing(
    db: AsyncSession, *, caller_service: str, request_id: str, website: str
) -> tuple[Read, bool]:
    row = (
        await db.execute(
            insert(Read)
            .values(caller_service=caller_service, request_id=request_id, website=website)
            .on_conflict_do_nothing(index_elements=["caller_service", "request_id"])
            .returning(Read)
        )
    ).scalar_one_or_none()
    if row is not None:
        await db.commit()
        return row, True
    await db.rollback()
    existing = await db.scalar(
        select(Read).where(Read.caller_service == caller_service, Read.request_id == request_id)
    )
    if existing is None:
        raise RuntimeError("request_id conflicted but no row could be read back")
    return existing, False


async def mark_dispatch_failed(db: AsyncSession, *, read_id: UUID) -> bool:
    where = (Read.id == read_id, Read.status == "pending")
    return await _fail(db, where, CustomerSearchErrorCode.DISPATCH_FAILED) == 1


async def claim_read(
    db: AsyncSession, *, read_id: UUID, ttl: timedelta, max_attempts: int
) -> ReadClaim | None:
    now = func.clock_timestamp()
    row = (
        await db.execute(
            update(Read)
            .where(
                Read.id == read_id,
                (Read.status == "pending")
                | ((Read.status == "running") & (Read.claim_expires_at <= now)),
                Read.attempt < max_attempts,
            )
            .values(
                status="running",
                attempt=Read.attempt + 1,
                claim_expires_at=now + positive_interval(ttl),
                started_at=func.coalesce(Read.started_at, now),
            )
            .returning(Read.attempt, Read.website)
        )
    ).one_or_none()
    await db.commit()
    if row is None:
        return None
    return ReadClaim(read_id=read_id, attempt=row.attempt, website=row.website)


def _held(claim: ReadClaim) -> tuple[Any, ...]:
    return (
        Read.id == claim.read_id,
        Read.attempt == claim.attempt,
        Read.status == "running",
        Read.claim_expires_at > func.clock_timestamp(),
    )


async def complete_read(db: AsyncSession, *, claim: ReadClaim, result: dict[str, Any]) -> bool:
    outcome = cast(
        CursorResult[Any],
        await db.execute(
            update(Read)
            .where(*_held(claim))
            .values(
                status="completed",
                result=result,
                claim_expires_at=None,
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    await db.commit()
    return outcome.rowcount == 1


async def fail_read(db: AsyncSession, *, claim: ReadClaim, code: CustomerSearchErrorCode) -> bool:
    return await _fail(db, _held(claim), code) == 1


async def stale_running(
    db: AsyncSession, *, max_attempts: int, limit: int
) -> list[tuple[UUID, int]]:
    rows = await db.execute(
        select(Read.id, Read.attempt)
        .where(
            Read.status == "running",
            Read.claim_expires_at <= func.clock_timestamp(),
            Read.attempt < max_attempts,
        )
        .limit(limit)
    )
    return [(row.id, row.attempt) for row in rows]


async def abandon_exhausted(db: AsyncSession, *, max_attempts: int) -> int:
    where = (
        Read.status == "running",
        Read.claim_expires_at <= func.clock_timestamp(),
        Read.attempt >= max_attempts,
    )
    return await _fail(db, where, CustomerSearchErrorCode.ABANDONED)


async def fail_lost_dispatches(db: AsyncSession, *, older_than: timedelta) -> int:
    where = (
        Read.status == "pending",
        Read.created_at <= func.clock_timestamp() - positive_interval(older_than),
    )
    return await _fail(db, where, CustomerSearchErrorCode.DISPATCH_LOST)


async def _fail(db: AsyncSession, where: tuple[Any, ...], code: CustomerSearchErrorCode) -> int:
    outcome = cast(
        CursorResult[Any],
        await db.execute(
            update(Read)
            .where(*where)
            .values(
                status="failed",
                error_code=code.value,
                error_message=CUSTOMER_SEARCH_ERROR_MESSAGES[code].replace("search", "read"),
                claim_expires_at=None,
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    await db.commit()
    return outcome.rowcount
