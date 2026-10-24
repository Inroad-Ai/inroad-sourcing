"""Read side of ATS job ingestion: the boards a domain's own site linked
to, and their postings. Writes stay in app/db/job_ingest.py. Postings are
shared public data (no caller column): any authorized reader of a domain's
research sees the same jobs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting

# A company with more listed roles than this is summarized by its counts.
MAX_POSTINGS = 200
_EXCERPT_CHARS = 500


@dataclass(frozen=True)
class BoardRow:
    id: UUID
    provider: str
    region: str
    board_token: str
    last_checked_at: datetime | None
    last_complete_scan_at: datetime | None
    discovered_from_url: str | None


@dataclass(frozen=True)
class PostingRow:
    board_id: UUID
    external_id: str
    title: str
    source_url: str
    locations: list[str]
    workplace_type: str | None
    department: str | None
    employment_type: str | None
    posted_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    description_excerpt: str | None


async def boards_for_domain(db: AsyncSession, *, domain: str) -> list[BoardRow]:
    rows = await db.execute(
        select(JobBoard, DomainJobBoard.discovered_from_url)
        .join(DomainJobBoard, DomainJobBoard.board_id == JobBoard.id)
        .where(DomainJobBoard.domain == domain)
        .order_by(JobBoard.provider, JobBoard.board_token)
    )
    return [
        BoardRow(
            id=board.id,
            provider=board.provider,
            region=board.region,
            board_token=board.board_token,
            last_checked_at=board.last_checked_at,
            last_complete_scan_at=board.last_complete_scan_at,
            discovered_from_url=discovered_from_url,
        )
        for board, discovered_from_url in rows.all()
    ]


async def open_postings(
    db: AsyncSession, *, board_ids: list[UUID], limit: int = MAX_POSTINGS
) -> list[PostingRow]:
    """Open postings only: a closed one is history, not an opening. Newest
    sighting first. The description is cut to an excerpt - full bodies stay
    in this service."""
    if not board_ids:
        return []
    rows = await db.execute(
        select(
            JobPosting.board_id,
            JobPosting.external_id,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.locations,
            JobPosting.workplace_type,
            JobPosting.department,
            JobPosting.employment_type,
            JobPosting.posted_at,
            JobPosting.first_seen_at,
            JobPosting.last_seen_at,
            func.left(JobPosting.description_text, _EXCERPT_CHARS).label("description_excerpt"),
        )
        .where(JobPosting.board_id.in_(board_ids), JobPosting.status == "open")
        .order_by(JobPosting.last_seen_at.desc(), JobPosting.title, JobPosting.external_id)
        .limit(limit)
    )
    return [PostingRow(**row._asdict()) for row in rows.all()]


async def posting_counts(db: AsyncSession, *, board_ids: list[UUID]) -> dict[str, int]:
    if not board_ids:
        return {}
    rows = await db.execute(
        select(JobPosting.status, func.count())
        .where(JobPosting.board_id.in_(board_ids))
        .group_by(JobPosting.status)
    )
    return {status: count for status, count in rows.all()}


async def domain_for_board(db: AsyncSession, *, provider: str, board_token: str) -> str | None:
    """The domain whose own site links to this board, when exactly one does.
    Two domains linking the same board is ambiguous: no answer."""
    rows = await db.execute(
        select(DomainJobBoard.domain)
        .join(JobBoard, JobBoard.id == DomainJobBoard.board_id)
        .where(JobBoard.provider == provider, JobBoard.board_token_key == board_token)
        .limit(2)
    )
    domains = list(rows.scalars())
    return domains[0] if len(domains) == 1 else None
