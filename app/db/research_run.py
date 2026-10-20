"""No RLS backstop on this database. This table has no user_id to filter by
- sourcing's authorization boundary for this run is the caller-supplied
request_id, not a session user."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.research_run import ResearchRun


async def get_by_request_id(db: AsyncSession, *, request_id: str) -> ResearchRun | None:
    result = await db.execute(select(ResearchRun).where(ResearchRun.request_id == request_id))
    return result.scalar_one_or_none()


async def get_by_id(db: AsyncSession, *, run_id: UUID) -> ResearchRun | None:
    result = await db.execute(select(ResearchRun).where(ResearchRun.id == run_id))
    return result.scalar_one_or_none()


async def create_or_get_existing(
    db: AsyncSession, *, request_id: str, domain: str
) -> tuple[ResearchRun, bool]:
    """Insert, backed by the UNIQUE constraint on request_id rather than a
    SELECT-then-INSERT - two concurrent requests with the same request_id
    race at the database, not in Python, and exactly one of them gets
    `created=True`. ON CONFLICT DO NOTHING means the losing statement
    returns no row instead of raising, so the caller still needs a
    follow-up SELECT to hand back the row the winner created."""
    stmt = (
        insert(ResearchRun)
        .values(request_id=request_id, domain=domain)
        .on_conflict_do_nothing(index_elements=["request_id"])
        .returning(ResearchRun)
    )
    result = await db.execute(stmt)
    row = result.scalar_one_or_none()
    if row is not None:
        await db.commit()
        return row, True

    await db.rollback()
    existing = await get_by_request_id(db, request_id=request_id)
    if existing is None:
        # Vanishingly unlikely (would mean the row was deleted between the
        # conflicting insert and this read) but not impossible - surfacing
        # it as a clear error beats returning None and letting the caller
        # hit an AttributeError.
        raise RuntimeError(f"request_id {request_id!r} conflicted but no row could be read back")
    return existing, False


async def claim_run(db: AsyncSession, *, run_id: UUID) -> bool:
    """Atomically pending -> running. Returns False if the row was not
    pending - this is the arq-retry-idempotency guarantee itself: a
    redelivered or retried job sees its own earlier attempt already
    claimed the run and no-ops instead of running the placeholder twice."""
    result = cast(
        CursorResult,
        await db.execute(
            update(ResearchRun)
            .where(ResearchRun.id == run_id, ResearchRun.status == "pending")
            .values(status="running", started_at=datetime.now(UTC))
        ),
    )
    await db.commit()
    return result.rowcount > 0


async def mark_completed(
    db: AsyncSession,
    *,
    run_id: UUID,
    discovery_result: dict[str, Any] | None = None,
    crawl_summary: dict[str, Any] | None = None,
    extraction_summary: dict[str, Any] | None = None,
    jobs_summary: dict[str, Any] | None = None,
) -> None:
    await db.execute(
        update(ResearchRun)
        .where(ResearchRun.id == run_id)
        .values(
            status="completed",
            completed_at=datetime.now(UTC),
            discovery_result=discovery_result,
            crawl_summary=crawl_summary,
            extraction_summary=extraction_summary,
            jobs_summary=jobs_summary,
        )
    )
    await db.commit()


async def mark_failed(
    db: AsyncSession,
    *,
    run_id: UUID,
    error_code: str,
    error_message: str,
    jobs_summary: dict[str, Any] | None = None,
) -> None:
    """`jobs_summary` is recorded even on failure: job ingestion commits
    independently of the rest of the run, so a failed run can still have
    ingested jobs and should say so."""
    await db.execute(
        update(ResearchRun)
        .where(ResearchRun.id == run_id)
        .values(
            status="failed",
            error_code=error_code,
            error_message=error_message,
            completed_at=datetime.now(UTC),
            jobs_summary=jobs_summary,
        )
    )
    await db.commit()
