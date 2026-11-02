"""Research-run persistence: per-caller idempotency, atomic claiming with a
fencing token, lease renewal, fenced completion and failure, caller retries
and the recovery sweep's queries. The same claim model as
app/db/people_run.py.

No RLS backstop on this database and no user_id: the authorization boundary
is the A-03 caller (`caller_service`), which every caller-facing read and
write filters on.

Every claim increments `attempt` and sets `claim_expires_at` from the
database clock. A running run can be taken over only once that lease has
passed. Everything a worker writes is conditional on its claim still being
held - same attempt, still running, lease not expired (`_held`) - so a
worker that lost its claim can never renew, finish, fail or add to the run."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.transaction_limits import positive_interval
from app.domain.research_outcomes import RUN_ERROR_MESSAGES, ResearchRunErrorCode
from app.models.research_run import ResearchRun


class ResearchRunClaimLostError(Exception):
    """This worker no longer holds the run's claim. Carries no data."""


@dataclass(frozen=True)
class ResearchRunClaim:
    run_id: UUID
    attempt: int
    domain: str


@dataclass(frozen=True)
class StaleResearchRun:
    run_id: UUID
    attempt: int


def _held(claim: ResearchRunClaim) -> tuple[Any, ...]:
    return (
        ResearchRun.id == claim.run_id,
        ResearchRun.attempt == claim.attempt,
        ResearchRun.status == "running",
        ResearchRun.claim_expires_at > func.clock_timestamp(),
    )


# --- caller-facing ---------------------------------------------------------------------


async def get_by_id(db: AsyncSession, *, run_id: UUID) -> ResearchRun | None:
    return await db.scalar(select(ResearchRun).where(ResearchRun.id == run_id))


async def get_for_caller(
    db: AsyncSession, *, caller_service: str, run_id: UUID
) -> ResearchRun | None:
    """Another caller's run reads as absent, exactly like a missing one."""
    return await db.scalar(
        select(ResearchRun).where(
            ResearchRun.id == run_id, ResearchRun.caller_service == caller_service
        )
    )


async def get_by_request_id(
    db: AsyncSession, *, caller_service: str, request_id: str
) -> ResearchRun | None:
    return await db.scalar(
        select(ResearchRun).where(
            ResearchRun.caller_service == caller_service, ResearchRun.request_id == request_id
        )
    )


async def create_or_get_existing(
    db: AsyncSession, *, caller_service: str, request_id: str, domain: str
) -> tuple[ResearchRun, bool]:
    """Insert, backed by UNIQUE (caller_service, request_id) rather than a
    SELECT-then-INSERT - two concurrent requests race at the database, and
    exactly one of them gets `created=True`. ON CONFLICT DO NOTHING means the
    losing statement returns no row instead of raising, so the caller still
    needs a follow-up SELECT to hand back the row the winner created."""
    stmt = (
        insert(ResearchRun)
        .values(caller_service=caller_service, request_id=request_id, domain=domain)
        .on_conflict_do_nothing(index_elements=["caller_service", "request_id"])
        .returning(ResearchRun)
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is not None:
        await db.commit()
        return row, True

    await db.rollback()
    existing = await get_by_request_id(db, caller_service=caller_service, request_id=request_id)
    if existing is None:
        # Would mean the row was deleted between the conflicting insert and
        # this read; a clear error beats returning None.
        raise RuntimeError("request_id conflicted but no row could be read back")
    return existing, False


async def create_or_reuse(
    db: AsyncSession,
    *,
    caller_service: str,
    request_id: str,
    domain: str,
    completed_within: timedelta,
    in_flight_within: timedelta,
) -> tuple[ResearchRun, bool, bool]:
    """Returns (run, created, reused). The request_id's own run wins; else,
    under a per-(caller, domain) transaction advisory lock, the caller's
    newest run for the domain that is still in flight (created within
    `in_flight_within`) or completed within `completed_within`; else a new
    run. The lock makes concurrent requests with different request_ids
    queue, so the second finds the first's run instead of starting another."""
    existing = await get_by_request_id(db, caller_service=caller_service, request_id=request_id)
    if existing is not None:
        return existing, False, False
    await db.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"research:{caller_service}:{domain}", 0)
            )
        )
    )
    now = func.clock_timestamp()
    eligible = ResearchRun.status.in_(("pending", "running")) & (
        ResearchRun.created_at > now - positive_interval(in_flight_within)
    )
    if completed_within > timedelta(0):  # 0: a forced refresh reuses no completed run
        eligible = eligible | (
            (ResearchRun.status == "completed")
            & (ResearchRun.completed_at > now - positive_interval(completed_within))
        )
    reusable = await db.scalar(
        select(ResearchRun)
        .where(
            ResearchRun.caller_service == caller_service,
            ResearchRun.domain == domain,
            eligible,
        )
        .order_by(ResearchRun.created_at.desc())
        .limit(1)
    )
    if reusable is not None:
        await db.commit()  # releases the lock
        return reusable, False, True
    run, created = await create_or_get_existing(
        db, caller_service=caller_service, request_id=request_id, domain=domain
    )
    return run, created, False


async def mark_dispatch_failed(db: AsyncSession, *, run_id: UUID) -> bool:
    """Only a run nobody has claimed: a worker that got the job anyway owns
    the run from then on."""
    return await _fail_where(
        db,
        (ResearchRun.id == run_id, ResearchRun.status == "pending"),
        ResearchRunErrorCode.DISPATCH_FAILED,
    )


async def reset_for_retry(
    db: AsyncSession,
    *,
    caller_service: str,
    run_id: UUID,
    retryable: Collection[ResearchRunErrorCode],
    max_attempts: int,
) -> ResearchRun | None:
    """failed -> pending for the owning caller, only for a retryable failure
    and only while attempts remain. One conditional UPDATE: a concurrent
    retry, or a completed run, changes nothing. Returns the reset run."""
    row = (
        await db.execute(
            update(ResearchRun)
            .where(
                ResearchRun.id == run_id,
                ResearchRun.caller_service == caller_service,
                ResearchRun.status == "failed",
                ResearchRun.error_code.in_([code.value for code in retryable]),
                ResearchRun.attempt < max_attempts,
            )
            .values(status="pending", error_code=None, error_message=None, completed_at=None)
            .returning(ResearchRun)
        )
    ).scalar_one_or_none()
    await db.commit()
    return row


# --- worker ------------------------------------------------------------------------------


async def claim_run(
    db: AsyncSession, *, run_id: UUID, ttl: timedelta, max_attempts: int
) -> ResearchRunClaim | None:
    """pending -> running, or a takeover of a running run whose lease has
    passed. One UPDATE, so two workers can never both win; the winner gets
    a fresh `attempt`. None when the run is not claimable (another worker
    holds it, it is finished, or it has used every attempt)."""
    now = func.clock_timestamp()
    row = (
        await db.execute(
            update(ResearchRun)
            .where(
                ResearchRun.id == run_id,
                (ResearchRun.status == "pending")
                | ((ResearchRun.status == "running") & (ResearchRun.claim_expires_at <= now)),
                ResearchRun.attempt < max_attempts,
            )
            .values(
                status="running",
                attempt=ResearchRun.attempt + 1,
                claim_expires_at=now + positive_interval(ttl),
                started_at=func.coalesce(ResearchRun.started_at, now),
            )
            .returning(ResearchRun.attempt, ResearchRun.domain)
        )
    ).one_or_none()
    await db.commit()
    if row is None:
        return None
    return ResearchRunClaim(run_id=run_id, attempt=row.attempt, domain=row.domain)


async def renew_claim(db: AsyncSession, *, claim: ResearchRunClaim, ttl: timedelta) -> None:
    result = cast(
        CursorResult,
        await db.execute(
            update(ResearchRun)
            .where(*_held(claim))
            .values(claim_expires_at=func.clock_timestamp() + positive_interval(ttl))
        ),
    )
    await db.commit()
    if result.rowcount != 1:
        raise ResearchRunClaimLostError


async def lock_claim(db: AsyncSession, *, claim: ResearchRunClaim, share: bool = False) -> bool:
    """Inside the caller's transaction, and without committing: True when
    the claim is held, with the run row locked until that transaction ends.
    A takeover needs the row lock, so nothing can take the run over between
    this check and the caller's commit."""
    stmt = select(ResearchRun.id).where(*_held(claim))
    stmt = stmt.with_for_update(read=share)
    return (await db.scalar(stmt)) is not None


async def complete_run(
    db: AsyncSession,
    *,
    claim: ResearchRunClaim,
    discovery_result: dict[str, Any] | None,
    crawl_summary: dict[str, Any] | None,
    extraction_summary: dict[str, Any] | None,
    jobs_summary: dict[str, Any] | None,
    careers_openings: list[dict[str, Any]] | None = None,
) -> None:
    """Commits everything the caller wrote in this transaction together with
    the completion, or nothing: on a lost claim the transaction is rolled
    back and ResearchRunClaimLostError raised."""
    result = cast(
        CursorResult,
        await db.execute(
            update(ResearchRun)
            .where(*_held(claim))
            .values(
                status="completed",
                completed_at=func.clock_timestamp(),
                claim_expires_at=None,
                discovery_result=discovery_result,
                crawl_summary=crawl_summary,
                extraction_summary=extraction_summary,
                jobs_summary=jobs_summary,
                careers_openings=careers_openings,
            )
        ),
    )
    if result.rowcount != 1:
        await db.rollback()
        raise ResearchRunClaimLostError
    await db.commit()


async def set_progress(
    db: AsyncSession, *, claim: ResearchRunClaim, progress: dict[str, Any]
) -> None:
    """Only while this worker still holds the run; a lost claim writes nothing."""
    await db.execute(update(ResearchRun).where(*_held(claim)).values(progress=progress))
    await db.commit()


async def fail_run(
    db: AsyncSession,
    *,
    claim: ResearchRunClaim,
    code: ResearchRunErrorCode,
    jobs_summary: dict[str, Any] | None = None,
) -> bool:
    """False when the claim was already lost: the newer holder's state
    stands. `jobs_summary` is kept if this attempt has none of its own, so a
    later failure never erases what an earlier attempt ingested."""
    return await _fail_where(db, _held(claim), code, jobs_summary=jobs_summary)


# --- recovery sweep ------------------------------------------------------------------------


async def stale_running_runs(
    db: AsyncSession, *, max_attempts: int, limit: int
) -> list[StaleResearchRun]:
    """Running runs whose lease passed and that may be claimed again. Read
    only: the next claim is what takes them, atomically."""
    rows = await db.execute(
        select(ResearchRun.id, ResearchRun.attempt)
        .where(
            ResearchRun.status == "running",
            ResearchRun.claim_expires_at <= func.clock_timestamp(),
            ResearchRun.attempt < max_attempts,
        )
        .order_by(ResearchRun.claim_expires_at)
        .limit(limit)
    )
    return [StaleResearchRun(run_id=row.id, attempt=row.attempt) for row in rows]


async def abandon_exhausted_runs(db: AsyncSession, *, max_attempts: int, limit: int) -> list[UUID]:
    """Running runs whose lease passed on their last allowed attempt."""
    return await _fail_batch(
        db,
        (
            ResearchRun.status == "running",
            ResearchRun.claim_expires_at <= func.clock_timestamp(),
            ResearchRun.attempt >= max_attempts,
        ),
        ResearchRunErrorCode.ABANDONED,
        limit=limit,
    )


async def fail_lost_dispatches(
    db: AsyncSession, *, older_than: timedelta, limit: int
) -> list[UUID]:
    """Pending runs no worker ever claimed: their job was lost."""
    return await _fail_batch(
        db,
        (
            ResearchRun.status == "pending",
            ResearchRun.created_at < func.clock_timestamp() - positive_interval(older_than),
        ),
        ResearchRunErrorCode.DISPATCH_LOST,
        limit=limit,
    )


# --- shared --------------------------------------------------------------------------------


def _failure_values(
    code: ResearchRunErrorCode, jobs_summary: dict[str, Any] | None = None
) -> dict[str, Any]:
    values: dict[str, Any] = {
        "status": "failed",
        "error_code": code.value,
        "error_message": RUN_ERROR_MESSAGES[code],
        "completed_at": func.clock_timestamp(),
        "claim_expires_at": None,
    }
    if jobs_summary is not None:
        values["jobs_summary"] = jobs_summary
    return values


async def _fail_where(
    db: AsyncSession,
    where: tuple[Any, ...],
    code: ResearchRunErrorCode,
    *,
    jobs_summary: dict[str, Any] | None = None,
) -> bool:
    result = cast(
        CursorResult,
        await db.execute(
            update(ResearchRun).where(*where).values(**_failure_values(code, jobs_summary))
        ),
    )
    await db.commit()
    return result.rowcount > 0


async def _fail_batch(
    db: AsyncSession, where: tuple[Any, ...], code: ResearchRunErrorCode, *, limit: int
) -> list[UUID]:
    """One statement, rows locked with SKIP LOCKED: concurrent sweeps close
    a given run at most once between them, and a run a worker is writing to
    right now is skipped this time round."""
    stale = (
        select(ResearchRun.id)
        .where(*where)
        .order_by(ResearchRun.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    result = await db.execute(
        update(ResearchRun)
        .where(ResearchRun.id.in_(stale), *where)
        .values(**_failure_values(code))
        .returning(ResearchRun.id)
    )
    ids = list(result.scalars())
    await db.commit()
    return ids


async def earlier_completed(
    db: AsyncSession, *, caller_service: str, domain: str, before: datetime, limit: int = 5
) -> list[ResearchRun]:
    """The caller's completed research of the domain finished before
    `before`, newest first: what a new run can carry forward."""
    return list(
        (
            await db.execute(
                select(ResearchRun)
                .where(
                    ResearchRun.caller_service == caller_service,
                    ResearchRun.domain == domain,
                    ResearchRun.status == "completed",
                    ResearchRun.completed_at < before,
                )
                .order_by(ResearchRun.completed_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
