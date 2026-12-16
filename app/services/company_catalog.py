"""What sourcing already holds about companies, for callers that plan work
over it (inroad-agents). Only stored public data; nothing is fetched here."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import company_catalog as catalog_db
from app.schemas.company_catalog import (
    CompanyRecord,
    CompanySearchResponse,
    CompanySummary,
    JobHit,
    JobSearchResponse,
    Lead,
    OpenJob,
    SignalSummary,
)


async def search(
    db: AsyncSession,
    *,
    q: str | None,
    country: str | None,
    source: str | None,
    hiring: bool,
    cursor: str | None,
    limit: int,
) -> CompanySearchResponse:
    rows = await catalog_db.search(
        db, q=q, country=country, source=source, hiring=hiring, cursor=cursor, limit=limit + 1
    )
    items = [CompanySummary.model_validate(r) for r in rows[:limit]]
    next_cursor = items[-1].domain if len(rows) > limit and items else None
    return CompanySearchResponse(items=items, next_cursor=next_cursor)


async def jobs(
    db: AsyncSession, *, q: str | None, country: str | None, remote: bool, limit: int
) -> JobSearchResponse:
    rows = await catalog_db.jobs(db, q=q, country=country, remote=remote, limit=limit)
    return JobSearchResponse(items=[JobHit.model_validate(r) for r in rows])


async def company(db: AsyncSession, domain: str) -> CompanyRecord | None:
    leads = [Lead.model_validate(r) for r in await catalog_db.leads(db, domain)]
    jobs_ = [OpenJob.model_validate(r) for r in await catalog_db.open_jobs(db, domain)]
    signals = [SignalSummary.model_validate(r) for r in await catalog_db.signals(db, domain)]
    if not (leads or jobs_ or signals):
        return None
    names = list(dict.fromkeys(lead.company_name for lead in leads))
    return CompanyRecord(domain=domain, names=names, leads=leads, open_jobs=jobs_, signals=signals)
