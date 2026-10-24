"""People-run persistence (PR #8): request_id idempotency, atomic claiming
with a fencing token, renewal and fenced completion. The same pattern as
app/db/signal_run.py, kept parallel (D7). None of these functions commit.

Every successful claim increments `attempt` and sets `claim_expires_at`
from the database clock; a running run can be taken over only once its
claim expired. Renewal and finish are conditional on (attempt, running,
not expired) in one UPDATE, so a worker whose claim was lost can never
renew or finish the run."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.transaction_limits import positive_interval
from app.domain.people_outcomes import (
    RUN_ERROR_MESSAGES,
    PeopleCollectionStatus,
    PeopleCollectionVerdict,
    PeopleRunErrorCode,
)
from app.models.people_run import PeopleRun


class PeopleRunClaimLostError(Exception):
    """This worker no longer holds the run's claim."""


@dataclass(frozen=True)
class PeopleRunClaim:
    run_id: UUID
    domain: str
    attempt: int


async def get_by_id(db: AsyncSession, *, run_id: UUID) -> PeopleRun | None:
    return await db.scalar(select(PeopleRun).where(PeopleRun.id == run_id))


# Serializes the dispatcher's live-run count and insert (Stage 5), so
# concurrent requests cannot both pass the cap. Distinct from the people
# write lock (app/db/people_suppression.PEOPLE_WRITE_LOCK).
PEOPLE_DISPATCH_LOCK = 7365000109


async def get_by_request_id(db: AsyncSession, *, request_id: str) -> PeopleRun | None:
    return await db.scalar(select(PeopleRun).where(PeopleRun.request_id == request_id))


async def take_dispatch_lock(db: AsyncSession) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": PEOPLE_DISPATCH_LOCK})


async def count_live_runs(db: AsyncSession) -> int:
    """Runs a worker may still be collecting for: pending, or running under
    an unexpired claim. A running run whose claim expired is the recovery
    sweep's, and its next attempt claims afresh."""
    now = func.clock_timestamp()
    count = await db.scalar(
        select(func.count())
        .select_from(PeopleRun)
        .where(
            or_(
                PeopleRun.status == "pending",
                (PeopleRun.status == "running") & (PeopleRun.claim_expires_at > now),
            )
        )
    )
    return int(count or 0)


async def mark_dispatch_failed(db: AsyncSession, *, run_id: UUID) -> bool:
    """pending -> failed / dispatch_failed, when the enqueue failed. Only a
    pending run: one a worker already claimed is not the dispatcher's."""
    code = PeopleRunErrorCode.DISPATCH_FAILED
    result = cast(
        CursorResult,
        await db.execute(
            update(PeopleRun)
            .where(PeopleRun.id == run_id, PeopleRun.status == "pending")
            .values(
                status="failed",
                error_code=code.value,
                error_message=RUN_ERROR_MESSAGES[code],
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    return result.rowcount == 1


async def create_or_get_existing(
    db: AsyncSession, *, request_id: str, domain: str
) -> tuple[PeopleRun, bool]:
    created = await db.scalar(
        insert(PeopleRun)
        .values(request_id=request_id, domain=domain)
        .on_conflict_do_nothing(index_elements=["request_id"])
        .returning(PeopleRun)
    )
    if created is not None:
        return created, True
    existing = await db.scalar(select(PeopleRun).where(PeopleRun.request_id == request_id))
    if existing is None:
        raise RuntimeError("request_id conflicted but no row could be read back")
    return existing, False


async def claim_run(
    db: AsyncSession, *, run_id: UUID, ttl: timedelta, max_attempts: int = 3
) -> PeopleRunClaim | None:
    now = func.clock_timestamp()
    row = (
        await db.execute(
            update(PeopleRun)
            .where(
                PeopleRun.id == run_id,
                or_(
                    PeopleRun.status == "pending",
                    (PeopleRun.status == "running") & (PeopleRun.claim_expires_at <= now),
                ),
                PeopleRun.attempt < max_attempts,
            )
            .values(
                status="running",
                attempt=PeopleRun.attempt + 1,
                claim_expires_at=now + positive_interval(ttl),
                started_at=func.coalesce(PeopleRun.started_at, now),
            )
            .returning(PeopleRun.domain, PeopleRun.attempt)
        )
    ).one_or_none()
    if row is None:
        return None
    return PeopleRunClaim(run_id=run_id, domain=row.domain, attempt=row.attempt)


async def renew_claim(db: AsyncSession, *, claim: PeopleRunClaim, ttl: timedelta) -> None:
    result = cast(
        CursorResult,
        await db.execute(
            update(PeopleRun)
            .where(*_held(claim))
            .values(claim_expires_at=func.clock_timestamp() + positive_interval(ttl))
        ),
    )
    if result.rowcount != 1:
        raise PeopleRunClaimLostError("claim expired or was taken over")


async def finish_run(
    db: AsyncSession, *, claim: PeopleRunClaim, verdict: PeopleCollectionVerdict
) -> None:
    failed = verdict.status is PeopleCollectionStatus.FAILED
    code = verdict.run_error_code if failed else None
    if failed and code is None:
        raise ValueError("a failed verdict carries a run error code")
    await _finish(
        db,
        claim=claim,
        status="failed" if failed else "completed",
        collection_status=verdict.status.value,
        error_code=code,
    )


async def fail_run(db: AsyncSession, *, claim: PeopleRunClaim, code: PeopleRunErrorCode) -> None:
    await _finish(db, claim=claim, status="failed", collection_status=None, error_code=code)


async def _finish(
    db: AsyncSession,
    *,
    claim: PeopleRunClaim,
    status: str,
    collection_status: str | None,
    error_code: PeopleRunErrorCode | None,
) -> None:
    result = cast(
        CursorResult,
        await db.execute(
            update(PeopleRun)
            .where(*_held(claim))
            .values(
                status=status,
                collection_status=collection_status,
                error_code=error_code.value if error_code else None,
                error_message=RUN_ERROR_MESSAGES[error_code] if error_code else None,
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    if result.rowcount != 1:
        raise PeopleRunClaimLostError("claim expired or was taken over")


def _held(claim: PeopleRunClaim) -> tuple[Any, ...]:
    return (
        PeopleRun.id == claim.run_id,
        PeopleRun.attempt == claim.attempt,
        PeopleRun.status == "running",
        PeopleRun.claim_expires_at > func.clock_timestamp(),
    )


@dataclass(frozen=True)
class StalePeopleRun:
    run_id: UUID
    attempt: int


async def stale_runs(
    db: AsyncSession, *, pending_grace: timedelta, limit: int
) -> list[StalePeopleRun]:
    """Runs no live worker is moving forward: pending longer than
    `pending_grace` (the dispatch was lost) or running with an expired claim
    (the worker died). Re-running them is safe: a run that is finished or
    held no-ops at the claim."""
    now = func.clock_timestamp()
    rows = await db.execute(
        select(PeopleRun.id, PeopleRun.attempt)
        .where(
            or_(
                (PeopleRun.status == "pending")
                & (PeopleRun.created_at < now - positive_interval(pending_grace)),
                (PeopleRun.status == "running") & (PeopleRun.claim_expires_at <= now),
            )
        )
        .order_by(PeopleRun.created_at)
        .limit(limit)
    )
    return [StalePeopleRun(row.id, row.attempt) for row in rows]


async def abandon_exhausted_runs(db: AsyncSession, *, max_attempts: int) -> int:
    """running + expired claim + no attempts left -> failed / run_abandoned,
    so no run stays running forever."""
    result = cast(
        CursorResult,
        await db.execute(
            update(PeopleRun)
            .where(
                PeopleRun.status == "running",
                PeopleRun.claim_expires_at <= func.clock_timestamp(),
                PeopleRun.attempt >= max_attempts,
            )
            .values(
                status="failed",
                error_code=PeopleRunErrorCode.RUN_ABANDONED.value,
                error_message=RUN_ERROR_MESSAGES[PeopleRunErrorCode.RUN_ABANDONED],
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    return result.rowcount
