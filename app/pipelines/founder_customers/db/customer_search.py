"""Customer-search persistence, the company-discovery run model
(app/db/company_discovery_run.py) for a new kind of run: per-caller
idempotency, a claim that increments `attempt` and sets a lease from the
database clock, and completion/failure writes that check the claim in the
same statement, so a worker that lost the search writes nothing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, select, type_coerce, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.transaction_limits import positive_interval
from app.pipelines.founder_customers.core.policy import (
    CUSTOMER_SEARCH_ERROR_MESSAGES,
    CustomerSearchErrorCode,
)
from app.pipelines.founder_customers.models.customer_search import CustomerSearch as Search


@dataclass(frozen=True)
class EarlierRun:
    """What a repeat search may reuse from an earlier completed one."""

    search_id: UUID
    competitors: list[Any]


@dataclass(frozen=True)
class SearchClaim:
    search_id: UUID
    attempt: int
    brief: dict[str, Any]


async def get_for_caller(
    db: AsyncSession, *, caller_service: str, search_id: UUID
) -> Search | None:
    return await db.scalar(
        select(Search).where(Search.id == search_id, Search.caller_service == caller_service)
    )


async def create_or_get_existing(
    db: AsyncSession, *, caller_service: str, request_id: str, brief: dict[str, Any]
) -> tuple[Search, bool]:
    row = (
        await db.execute(
            insert(Search)
            .values(caller_service=caller_service, request_id=request_id, brief=brief)
            .on_conflict_do_nothing(index_elements=["caller_service", "request_id"])
            .returning(Search)
        )
    ).scalar_one_or_none()
    if row is not None:
        await db.commit()
        return row, True
    await db.rollback()
    existing = await db.scalar(
        select(Search).where(
            Search.caller_service == caller_service, Search.request_id == request_id
        )
    )
    if existing is None:
        raise RuntimeError("request_id conflicted but no row could be read back")
    return existing, False


async def mark_dispatch_failed(db: AsyncSession, *, search_id: UUID) -> bool:
    return await _fail(
        db,
        (Search.id == search_id, Search.status == "pending"),
        CustomerSearchErrorCode.DISPATCH_FAILED,
    )


async def claim_search(
    db: AsyncSession, *, search_id: UUID, ttl: timedelta, max_attempts: int
) -> SearchClaim | None:
    now = func.clock_timestamp()
    row = (
        await db.execute(
            update(Search)
            .where(
                Search.id == search_id,
                (Search.status == "pending")
                | ((Search.status == "running") & (Search.claim_expires_at <= now)),
                Search.attempt < max_attempts,
            )
            .values(
                status="running",
                attempt=Search.attempt + 1,
                claim_expires_at=now + positive_interval(ttl),
                started_at=func.coalesce(Search.started_at, now),
            )
            .returning(Search.attempt, Search.brief)
        )
    ).one_or_none()
    await db.commit()
    if row is None:
        return None
    return SearchClaim(search_id=search_id, attempt=row.attempt, brief=row.brief)


async def latest_same_product(
    db: AsyncSession,
    *,
    search_id: UUID,
    same: dict[str, Any],
    max_age: timedelta,
    reused_flag: str,
) -> EarlierRun | None:
    """The latest completed search of the same caller whose brief has these
    exact top-level parts, finished within max_age, with a model-made plan
    and at least one competitor. A search that itself reused an earlier one
    is skipped, so max_age counts from when the competitors were really searched."""
    owner = select(Search.caller_service).where(Search.id == search_id).scalar_subquery()
    row = (
        await db.execute(
            select(Search.id, Search.result["competitors"].label("competitors"))
            .where(
                Search.caller_service == owner,
                Search.id != search_id,
                Search.status == "completed",
                Search.completed_at > func.clock_timestamp() - positive_interval(max_age),
                Search.plan["source"].astext == "model",
                # A search for more competitors holds only the extra ones.
                func.coalesce(Search.brief["task"].astext, "all") == "all",
                func.jsonb_typeof(Search.result["competitors"]) == "array",
                Search.result["competitors"] != type_coerce([], JSONB),
                Search.result[("usage", reused_flag)].is_(None),
                *(Search.brief[part] == type_coerce(value, JSONB) for part, value in same.items()),
            )
            .order_by(Search.completed_at.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return EarlierRun(search_id=row.id, competitors=row.competitors)


def _held(claim: SearchClaim) -> tuple[Any, ...]:
    return (
        Search.id == claim.search_id,
        Search.attempt == claim.attempt,
        Search.status == "running",
        Search.claim_expires_at > func.clock_timestamp(),
    )


async def complete_search(
    db: AsyncSession,
    *,
    claim: SearchClaim,
    result: dict[str, Any],
    plan: dict[str, Any] | None = None,
) -> bool:
    outcome = cast(
        CursorResult[Any],
        await db.execute(
            update(Search)
            .where(*_held(claim))
            .values(
                status="completed",
                result=result,
                plan=plan,
                claim_expires_at=None,
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    await db.commit()
    return outcome.rowcount == 1


async def fail_search(
    db: AsyncSession,
    *,
    claim: SearchClaim,
    code: CustomerSearchErrorCode,
    result: dict[str, Any] | None = None,
) -> bool:
    values: dict[str, Any] = {"result": result} if result is not None else {}
    return await _fail(db, _held(claim), code, **values)


async def stale_running(
    db: AsyncSession, *, max_attempts: int, limit: int
) -> list[tuple[UUID, int]]:
    rows = await db.execute(
        select(Search.id, Search.attempt)
        .where(
            Search.status == "running",
            Search.claim_expires_at <= func.clock_timestamp(),
            Search.attempt < max_attempts,
        )
        .limit(limit)
    )
    return [(row.id, row.attempt) for row in rows]


async def abandon_exhausted(db: AsyncSession, *, max_attempts: int) -> int:
    return await _count_fail(
        db,
        (
            Search.status == "running",
            Search.claim_expires_at <= func.clock_timestamp(),
            Search.attempt >= max_attempts,
        ),
        CustomerSearchErrorCode.ABANDONED,
    )


async def fail_lost_dispatches(db: AsyncSession, *, older_than: timedelta) -> int:
    return await _count_fail(
        db,
        (
            Search.status == "pending",
            Search.created_at <= func.clock_timestamp() - positive_interval(older_than),
        ),
        CustomerSearchErrorCode.DISPATCH_LOST,
    )


async def _fail(
    db: AsyncSession, where: tuple[Any, ...], code: CustomerSearchErrorCode, **extra: Any
) -> bool:
    return await _count_fail(db, where, code, **extra) == 1


async def _count_fail(
    db: AsyncSession, where: tuple[Any, ...], code: CustomerSearchErrorCode, **extra: Any
) -> int:
    outcome = cast(
        CursorResult[Any],
        await db.execute(
            update(Search)
            .where(*where)
            .values(
                status="failed",
                error_code=code.value,
                error_message=CUSTOMER_SEARCH_ERROR_MESSAGES[code],
                claim_expires_at=None,
                completed_at=func.clock_timestamp(),
                **extra,
            )
        ),
    )
    await db.commit()
    return outcome.rowcount
