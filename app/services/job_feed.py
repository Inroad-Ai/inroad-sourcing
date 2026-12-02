"""Open ATS postings as a feed, for inroad-intelligence's matching. A read
only: nothing is fetched and nothing is written. The cursor is the same
scheme the signal feed uses, so a consumer keeps its own position."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db import job_reads
from app.schemas.job_feed import JobFeedItem, JobFeedResponse

# Postings carry their description, so a page is far larger than a signal's.
MAX_FEED_PAGE_SIZE = 100


async def feed(
    db: AsyncSession, *, limit: int, cursor: str | None, since: datetime | None = None
) -> JobFeedResponse:
    """Open postings across every company, oldest seen first, after
    `cursor` or first seen at or after `since` - which lets a consumer
    re-read a window it may have missed - but not both."""
    if not 1 <= limit <= MAX_FEED_PAGE_SIZE:
        raise AppError("invalid_limit", f"limit must be 1..{MAX_FEED_PAGE_SIZE}", status_code=422)
    after = _position(cursor, since)
    rows = await job_reads.list_jobs_feed(db, after=after, limit=limit)
    items = [
        JobFeedItem(
            job_id=row.id,
            domain=row.domain,
            provider=row.provider,
            board_token=row.board_token,
            external_id=row.external_id,
            title=row.title,
            url=row.source_url,
            locations=list(row.locations),
            workplace_type=row.workplace_type,
            department=row.department,
            employment_type=row.employment_type,
            country=row.country,
            posted_at=row.posted_at,
            first_seen_at=row.first_seen_at,
            last_seen_at=row.last_seen_at,
            description=row.description_text,
        )
        for row in rows
    ]
    next_cursor = _encode(rows[-1].first_seen_at, rows[-1].id) if rows else cursor
    return JobFeedResponse(generated_at=datetime.now(UTC), items=items, next_cursor=next_cursor)


def _position(cursor: str | None, since: datetime | None) -> tuple[datetime, UUID] | None:
    if cursor and since is not None:
        raise AppError("invalid_position", "Pass cursor or since, not both", status_code=422)
    if cursor:
        return _decode(cursor)
    if since is None:
        return None
    if since.tzinfo is None:
        raise AppError("invalid_since", "since must carry a time zone", status_code=422)
    # The nil UUID sorts first, so (since, nil) admits every row seen at `since`.
    return since.astimezone(UTC), UUID(int=0)


def _encode(at: datetime, job_id: UUID) -> str:
    raw = json.dumps([at.isoformat(), str(job_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        when, job_id = json.loads(base64.urlsafe_b64decode(padded.encode()))
        if not isinstance(when, str) or not isinstance(job_id, str):
            raise TypeError("cursor fields must be strings")
        parsed = datetime.fromisoformat(when)
        if parsed.tzinfo is None:
            raise ValueError("naive")
        # Normalized here so an offset at the edge of the datetime range
        # fails as a bad cursor, not later inside the database driver.
        return parsed.astimezone(UTC), UUID(job_id)
    except (ValueError, TypeError, OverflowError, binascii.Error, json.JSONDecodeError) as exc:
        raise AppError("invalid_cursor", "cursor is not usable", status_code=422) from exc
