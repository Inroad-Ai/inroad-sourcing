"""Description retention for stored job postings. A posting's full text is
kept only while it is useful: once the posting has not been seen on its
board for the retention window, its description is cleared. The row itself
stays (title, link, dates), so history and first-seen dates survive; only
the bulk of its storage goes.

content_hash is reset with it, to a value no real hash can equal: the
ingest upsert rewrites content only when the hash differs, so a posting
that reappears unchanged must still compare as changed to get its
description back."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job_posting import JobPosting

CLEARED_HASH = "retention-cleared"


async def clear_stale_descriptions(db: AsyncSession, *, unseen_before: datetime, limit: int) -> int:
    """Clears up to `limit` descriptions of postings last seen before
    `unseen_before`. Returns how many were cleared; the caller commits.
    Rows another transaction holds are skipped, never waited on.

    The batch is a CTE, which Postgres runs once. As a plain subquery it can be
    run again for each row, and with SKIP LOCKED every run picks other rows, so
    more than `limit` were cleared."""
    batch = (
        select(JobPosting.id)
        .where(
            JobPosting.description_text.is_not(None),
            JobPosting.last_seen_at < unseen_before,
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
        .cte("batch")
    )
    result = await db.execute(
        update(JobPosting)
        .where(JobPosting.id.in_(select(batch.c.id)))
        .values(description_text=None, content_hash=CLEARED_HASH)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
