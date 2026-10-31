"""Company-discovery run persistence. The research-run model in miniature
(app/db/research_run.py): per-caller idempotency, a claim that increments
`attempt` and sets a lease from the database clock, and completion/failure
writes that check the claim in the same statement, so a worker that lost
the run writes nothing. Discovery is short (its deadline is well inside the
lease), so there is no heartbeat."""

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
from app.domain.company_discovery import DISCOVERY_ERROR_MESSAGES, DiscoveryErrorCode
from app.models.company_discovery_run import CompanyDiscoveryRun as Run


@dataclass(frozen=True)
class DiscoveryClaim:
    run_id: UUID
    attempt: int
    request: dict[str, Any]


async def get_for_caller(db: AsyncSession, *, caller_service: str, run_id: UUID) -> Run | None:
    return await db.scalar(
        select(Run).where(Run.id == run_id, Run.caller_service == caller_service)
    )


async def create_or_get_existing(
    db: AsyncSession, *, caller_service: str, request_id: str, request: dict[str, Any]
) -> tuple[Run, bool]:
    row = (
        await db.execute(
            insert(Run)
            .values(caller_service=caller_service, request_id=request_id, request=request)
            .on_conflict_do_nothing(index_elements=["caller_service", "request_id"])
            .returning(Run)
        )
    ).scalar_one_or_none()
    if row is not None:
        await db.commit()
        return row, True
    await db.rollback()
    existing = await db.scalar(
        select(Run).where(Run.caller_service == caller_service, Run.request_id == request_id)
    )
    if existing is None:
        raise RuntimeError("request_id conflicted but no row could be read back")
    return existing, False


async def mark_dispatch_failed(db: AsyncSession, *, run_id: UUID) -> bool:
    return await _fail(
        db, (Run.id == run_id, Run.status == "pending"), DiscoveryErrorCode.DISPATCH_FAILED
    )


async def claim_run(
    db: AsyncSession, *, run_id: UUID, ttl: timedelta, max_attempts: int
) -> DiscoveryClaim | None:
    now = func.clock_timestamp()
    row = (
        await db.execute(
            update(Run)
            .where(
                Run.id == run_id,
                (Run.status == "pending")
                | ((Run.status == "running") & (Run.claim_expires_at <= now)),
                Run.attempt < max_attempts,
            )
            .values(
                status="running",
                attempt=Run.attempt + 1,
                claim_expires_at=now + positive_interval(ttl),
                started_at=func.coalesce(Run.started_at, now),
            )
            .returning(Run.attempt, Run.request)
        )
    ).one_or_none()
    await db.commit()
    if row is None:
        return None
    return DiscoveryClaim(run_id=run_id, attempt=row.attempt, request=row.request)


def _held(claim: DiscoveryClaim) -> tuple[Any, ...]:
    return (
        Run.id == claim.run_id,
        Run.attempt == claim.attempt,
        Run.status == "running",
        Run.claim_expires_at > func.clock_timestamp(),
    )


async def lock_claim(db: AsyncSession, *, claim: DiscoveryClaim) -> bool:
    """Inside the caller's transaction, without committing: True when the
    claim is held, with the run row locked until that transaction ends, so a
    worker that lost the run writes nothing alongside it."""
    stmt = select(Run.id).where(*_held(claim)).with_for_update(read=True)
    return (await db.scalar(stmt)) is not None


async def complete_run(db: AsyncSession, *, claim: DiscoveryClaim, result: dict[str, Any]) -> bool:
    outcome = cast(
        CursorResult[Any],
        await db.execute(
            update(Run)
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


async def fail_run(
    db: AsyncSession,
    *,
    claim: DiscoveryClaim,
    code: DiscoveryErrorCode,
    result: dict[str, Any] | None = None,
) -> bool:
    values: dict[str, Any] = {"result": result} if result is not None else {}
    return await _fail(db, _held(claim), code, **values)


async def stale_running(
    db: AsyncSession, *, max_attempts: int, limit: int
) -> list[tuple[UUID, int]]:
    rows = await db.execute(
        select(Run.id, Run.attempt)
        .where(
            Run.status == "running",
            Run.claim_expires_at <= func.clock_timestamp(),
            Run.attempt < max_attempts,
        )
        .limit(limit)
    )
    return [(row.id, row.attempt) for row in rows]


async def abandon_exhausted(db: AsyncSession, *, max_attempts: int) -> int:
    return await _count_fail(
        db,
        (
            Run.status == "running",
            Run.claim_expires_at <= func.clock_timestamp(),
            Run.attempt >= max_attempts,
        ),
        DiscoveryErrorCode.ABANDONED,
    )


async def fail_lost_dispatches(db: AsyncSession, *, older_than: timedelta) -> int:
    return await _count_fail(
        db,
        (
            Run.status == "pending",
            Run.created_at <= func.clock_timestamp() - positive_interval(older_than),
        ),
        DiscoveryErrorCode.DISPATCH_LOST,
    )


async def _fail(
    db: AsyncSession, where: tuple[Any, ...], code: DiscoveryErrorCode, **extra: Any
) -> bool:
    return await _count_fail(db, where, code, **extra) == 1


async def _count_fail(
    db: AsyncSession, where: tuple[Any, ...], code: DiscoveryErrorCode, **extra: Any
) -> int:
    outcome = cast(
        CursorResult[Any],
        await db.execute(
            update(Run)
            .where(*where)
            .values(
                status="failed",
                error_code=code.value,
                error_message=DISCOVERY_ERROR_MESSAGES[code],
                claim_expires_at=None,
                completed_at=func.clock_timestamp(),
                **extra,
            )
        ),
    )
    await db.commit()
    return outcome.rowcount
