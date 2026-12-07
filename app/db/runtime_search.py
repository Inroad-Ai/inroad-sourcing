"""Reads for runtime search: a wider match on the job index and the register
leads that already have a domain. Read only; both return at most `limit`
rows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.job_reads import IndexPostingRow
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting
from app.models.register_discovery import RegisterDiscovery

MAX_TERMS = 8


@dataclass(frozen=True)
class RegisterLeadRow:
    domain: str
    company_name: str
    country: str
    source: str


def _like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def search_job_index(
    db: AsyncSession,
    *,
    title_terms: list[str],
    location: str | None,
    limit: int,
    seen_since: datetime,
) -> list[IndexPostingRow]:
    """Open postings seen on their board since `seen_since` whose title or
    description holds any term, on boards tied to exactly one domain. Wider
    than the discovery index lookup, which wants every term of a role in the
    title and a sighting in the last day. Each row carries the posting."""
    terms = [t for t in title_terms if t][:MAX_TERMS]
    if not terms:
        return []
    single_owner = (
        select(DomainJobBoard.board_id)
        .group_by(DomainJobBoard.board_id)
        .having(func.count() == 1)
        .scalar_subquery()
    )
    matches = or_(
        *(JobPosting.title.ilike(_like(t)) for t in terms),
        *(JobPosting.description_text.ilike(_like(t)) for t in terms),
    )
    place = func.array_to_string(JobPosting.locations, " ")
    near = case((place.ilike(_like(location)), 0), else_=1) if location else literal(0)
    rows = await db.execute(
        select(
            DomainJobBoard.domain,
            JobBoard.provider,
            JobBoard.region,
            JobBoard.board_token,
            JobPosting.external_id,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.content_hash,
            JobPosting.locations,
            JobPosting.country,
            JobPosting.workplace_type,
            JobPosting.employment_type,
            JobPosting.posted_at,
            JobPosting.description_text,
        )
        .join(JobBoard, JobBoard.id == JobPosting.board_id)
        .join(DomainJobBoard, DomainJobBoard.board_id == JobPosting.board_id)
        .where(
            JobPosting.status == "open",
            JobPosting.last_seen_at >= seen_since,
            JobPosting.board_id.in_(single_owner),
            matches,
        )
        .order_by(near, JobPosting.last_seen_at.desc())
        .limit(limit)
    )
    return [IndexPostingRow(**row._asdict()) for row in rows.all()]


async def search_register_leads(
    db: AsyncSession, *, keywords: list[str], country: str | None, limit: int
) -> list[RegisterLeadRow]:
    terms = [k for k in keywords if k][:MAX_TERMS]
    if not terms:
        return []
    matches = or_(
        *(RegisterDiscovery.company_name.ilike(_like(k)) for k in terms),
        *(RegisterDiscovery.industry_hint.ilike(_like(k)) for k in terms),
    )
    query = select(
        RegisterDiscovery.domain,
        RegisterDiscovery.company_name,
        RegisterDiscovery.country,
        RegisterDiscovery.source,
    ).where(RegisterDiscovery.domain.is_not(None), matches)
    if country:
        query = query.where(
            or_(
                RegisterDiscovery.country.ilike(_like(country)),
                RegisterDiscovery.region.ilike(_like(country)),
            )
        )
    rows = await db.execute(query.order_by(RegisterDiscovery.discovered_at.desc()).limit(limit))
    return [RegisterLeadRow(**row._asdict()) for row in rows.all()]
