"""Signal-run persistence (PR #7): request_id idempotency, atomic claiming
with a fencing token, claim renewal, recovery of a crashed run, and fenced
completion. None of these functions commit - the caller owns the
transaction (claim and renew should be committed at once so other workers
see them).

Fencing. Every successful claim increments `attempt` and sets
`claim_expires_at` from the database clock. A claim can be taken from a
running run only once it has expired, which is how a run whose worker died
is recovered (research_runs has no such path). Renewal and finish are
conditional on (attempt, still running, not expired) in one UPDATE, so a
worker whose claim expired - and possibly was taken over - can never renew
or finish the run; it gets RunClaimLostError and must stop."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.transaction_limits import positive_interval
from app.domain.signal_outcomes import (
    RUN_ERROR_MESSAGES,
    CollectionStatus,
    CollectionVerdict,
    ProviderOutcome,
    RunErrorCode,
)
from app.domain.signals import SignalProvider
from app.models.signal_provider_attempt import SignalProviderAttempt
from app.models.signal_run import SignalRun


class RunClaimLostError(Exception):
    """This worker no longer holds the run's claim."""


@dataclass(frozen=True)
class RunClaim:
    run_id: UUID
    domain: str
    attempt: int


async def get_by_id(db: AsyncSession, *, run_id: UUID) -> SignalRun | None:
    return await db.scalar(select(SignalRun).where(SignalRun.id == run_id))


async def create_or_get_existing(
    db: AsyncSession, *, request_id: str, domain: str
) -> tuple[SignalRun, bool]:
    """Backed by the UNIQUE request_id constraint, as for research runs: two
    concurrent requests race at the database and exactly one gets
    created=True. The caller compares `domain` to detect a reused
    request_id (a 409 at the API, Stage 5)."""
    created = await db.scalar(
        insert(SignalRun)
        .values(request_id=request_id, domain=domain)
        .on_conflict_do_nothing(index_elements=["request_id"])
        .returning(SignalRun)
    )
    if created is not None:
        return created, True
    existing = await db.scalar(select(SignalRun).where(SignalRun.request_id == request_id))
    if existing is None:
        raise RuntimeError("request_id conflicted but no row could be read back")
    return existing, False


async def claim_run(
    db: AsyncSession, *, run_id: UUID, ttl: timedelta, max_attempts: int = 3
) -> RunClaim | None:
    """pending -> running, or take over a running run whose claim expired.
    None when the run is finished, held by a live claim (a duplicate or
    concurrent delivery, which must no-op), or already claimed
    `max_attempts` times (workers keep dying on it; the recovery sweep
    abandons it - see abandon_exhausted_runs)."""
    now = func.clock_timestamp()
    row = (
        await db.execute(
            update(SignalRun)
            .where(
                SignalRun.id == run_id,
                or_(
                    SignalRun.status == "pending",
                    (SignalRun.status == "running") & (SignalRun.claim_expires_at <= now),
                ),
                SignalRun.attempt < max_attempts,
            )
            .values(
                status="running",
                attempt=SignalRun.attempt + 1,
                claim_expires_at=now + positive_interval(ttl),
                started_at=func.coalesce(SignalRun.started_at, now),
            )
            .returning(SignalRun.domain, SignalRun.attempt)
        )
    ).one_or_none()
    if row is None:
        return None
    return RunClaim(run_id=run_id, domain=row.domain, attempt=row.attempt)


async def renew_claim(db: AsyncSession, *, claim: RunClaim, ttl: timedelta) -> None:
    now = func.clock_timestamp()
    result = cast(
        CursorResult,
        await db.execute(
            update(SignalRun)
            .where(*_held(claim))
            .values(claim_expires_at=now + positive_interval(ttl))
        ),
    )
    if result.rowcount != 1:
        raise RunClaimLostError("claim expired or was taken over")


async def finish_run(
    db: AsyncSession,
    *,
    claim: RunClaim,
    verdict: CollectionVerdict,
    summary: dict[str, Any] | None,
) -> None:
    """Record the run's verdict - completed for ok/partial, failed with the
    verdict's generic code otherwise - only if this claim still holds."""
    failed = verdict.status is CollectionStatus.FAILED
    code = verdict.run_error_code if failed else None
    if failed and code is None:
        raise ValueError("a failed verdict carries a run error code")
    await _finish(
        db,
        claim=claim,
        status="failed" if failed else "completed",
        collection_status=verdict.status.value,
        error_code=code,
        summary=summary,
    )


async def fail_run(
    db: AsyncSession,
    *,
    claim: RunClaim,
    code: RunErrorCode,
    summary: dict[str, Any] | None = None,
) -> None:
    """A run that failed before reaching a verdict (e.g. collection disabled
    between enqueue and execution, or an unexpected error)."""
    await _finish(
        db, claim=claim, status="failed", collection_status=None, error_code=code, summary=summary
    )


async def mark_dispatch_failed(db: AsyncSession, *, run_id: UUID) -> bool:
    """pending -> failed when the enqueue failed after the row was created.
    False if the run was already claimed (the job did get through)."""
    result = cast(
        CursorResult,
        await db.execute(
            update(SignalRun)
            .where(SignalRun.id == run_id, SignalRun.status == "pending")
            .values(
                status="failed",
                error_code=RunErrorCode.DISPATCH_FAILED.value,
                error_message=RUN_ERROR_MESSAGES[RunErrorCode.DISPATCH_FAILED],
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    return result.rowcount == 1


async def _finish(
    db: AsyncSession,
    *,
    claim: RunClaim,
    status: str,
    collection_status: str | None,
    error_code: RunErrorCode | None,
    summary: dict[str, Any] | None,
) -> None:
    result = cast(
        CursorResult,
        await db.execute(
            update(SignalRun)
            .where(*_held(claim))
            .values(
                status=status,
                collection_status=collection_status,
                error_code=error_code.value if error_code else None,
                error_message=RUN_ERROR_MESSAGES[error_code] if error_code else None,
                summary=summary,
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    if result.rowcount != 1:
        raise RunClaimLostError("claim expired or was taken over")


@dataclass(frozen=True)
class StaleRun:
    run_id: UUID
    attempt: int


async def completed_in_run(
    db: AsyncSession, *, run_id: UUID, domain: str, provider: SignalProvider
) -> bool:
    """Whether an earlier attempt of this same run already completed this
    provider (a retry after a takeover finds its own data, not another run's)."""
    found = await db.scalar(
        select(SignalProviderAttempt.id)
        .where(
            SignalProviderAttempt.signal_run_id == run_id,
            SignalProviderAttempt.domain == domain,
            SignalProviderAttempt.provider == provider.value,
            SignalProviderAttempt.outcome.in_(
                (ProviderOutcome.SUCCEEDED.value, ProviderOutcome.NO_SOURCES.value)
            ),
        )
        .limit(1)
    )
    return found is not None


async def stale_runs(db: AsyncSession, *, pending_grace: timedelta, limit: int) -> list[StaleRun]:
    """Runs no live worker is moving forward: pending for longer than
    `pending_grace` (the queued job was lost), or running with an expired
    claim (the worker died). Re-enqueueing them is safe - a job that finds
    the run finished or held no-ops."""
    now = func.clock_timestamp()
    rows = await db.execute(
        select(SignalRun.id, SignalRun.attempt)
        .where(
            or_(
                (SignalRun.status == "pending")
                & (SignalRun.created_at < now - positive_interval(pending_grace)),
                (SignalRun.status == "running") & (SignalRun.claim_expires_at <= now),
            )
        )
        .order_by(SignalRun.created_at)
        .limit(limit)
    )
    return [StaleRun(row.id, row.attempt) for row in rows]


async def abandon_exhausted_runs(db: AsyncSession, *, max_attempts: int) -> int:
    """running + expired claim + no attempts left -> failed/run_abandoned,
    so no run stays `running` forever."""
    result = cast(
        CursorResult,
        await db.execute(
            update(SignalRun)
            .where(
                SignalRun.status == "running",
                SignalRun.claim_expires_at <= func.clock_timestamp(),
                SignalRun.attempt >= max_attempts,
            )
            .values(
                status="failed",
                error_code=RunErrorCode.RUN_ABANDONED.value,
                error_message=RUN_ERROR_MESSAGES[RunErrorCode.RUN_ABANDONED],
                completed_at=func.clock_timestamp(),
            )
        ),
    )
    return result.rowcount


def _held(claim: RunClaim) -> tuple[Any, ...]:
    return (
        SignalRun.id == claim.run_id,
        SignalRun.status == "running",
        SignalRun.attempt == claim.attempt,
        SignalRun.claim_expires_at > func.clock_timestamp(),
    )
