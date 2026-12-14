"""Reads over what sourcing already holds about companies: register leads,
open postings on linked boards, and signals. No crawl, no research run."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SEARCH = text(
    """
    WITH grouped AS (
      SELECT domain,
             (array_agg(company_name ORDER BY discovered_at DESC))[1] AS name,
             array_agg(DISTINCT source ORDER BY source) AS sources,
             (array_agg(country ORDER BY discovered_at DESC))[1] AS country,
             (array_agg(industry_hint ORDER BY discovered_at DESC)
                FILTER (WHERE industry_hint IS NOT NULL))[1] AS industry
      FROM sourcing.register_discoveries
      WHERE domain IS NOT NULL
        AND (CAST(:pattern AS text) IS NULL
             OR company_name ILIKE :pattern OR industry_hint ILIKE :pattern
             OR domain ILIKE :pattern)
        AND (CAST(:country AS text) IS NULL OR country = :country)
        AND (CAST(:source AS text) IS NULL OR source = :source)
        AND (CAST(:cursor AS text) IS NULL OR domain > :cursor)
      GROUP BY domain
    )
    SELECT g.domain, g.name, g.sources, g.country, g.industry, j.open_jobs
    FROM grouped g
    CROSS JOIN LATERAL (
      SELECT count(*)::int AS open_jobs
      FROM sourcing.domain_job_boards d
      JOIN sourcing.job_postings p ON p.board_id = d.board_id AND p.status = 'open'
      WHERE d.domain = g.domain
    ) j
    WHERE NOT CAST(:hiring AS boolean) OR j.open_jobs > 0
    ORDER BY g.domain
    LIMIT :limit
    """
)

_JOBS = text(
    """
    SELECT d.domain, p.title, p.source_url, p.locations, p.workplace_type, p.country,
           p.posted_at
    FROM sourcing.job_postings p
    JOIN sourcing.domain_job_boards d ON d.board_id = p.board_id
    WHERE p.status = 'open'
      AND (CAST(:pattern AS text) IS NULL OR p.title ILIKE :pattern)
      AND (CAST(:country AS text) IS NULL OR p.country = :country)
      AND (NOT CAST(:remote AS boolean) OR p.workplace_type = 'remote')
    ORDER BY p.posted_at DESC NULLS LAST, p.id
    LIMIT :limit
    """
)


def _pattern(q: str | None) -> str | None:
    if not q:
        return None
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def search(
    db: AsyncSession,
    *,
    q: str | None,
    country: str | None,
    source: str | None,
    hiring: bool,
    cursor: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    rows = await db.execute(
        _SEARCH,
        {
            "pattern": _pattern(q),
            "country": country,
            "source": source,
            "hiring": hiring,
            "cursor": cursor,
            "limit": limit,
        },
    )
    return [dict(r._mapping) for r in rows]


async def jobs(
    db: AsyncSession, *, q: str | None, country: str | None, remote: bool, limit: int
) -> list[dict[str, Any]]:
    rows = await db.execute(
        _JOBS, {"pattern": _pattern(q), "country": country, "remote": remote, "limit": limit}
    )
    return [dict(r._mapping) for r in rows]


async def leads(db: AsyncSession, domain: str) -> list[dict[str, Any]]:
    rows = await db.execute(
        text(
            "SELECT source, company_name, country, region, industry_hint, discovered_at "
            "FROM sourcing.register_discoveries WHERE domain = :domain "
            "ORDER BY discovered_at DESC LIMIT 50"
        ),
        {"domain": domain},
    )
    return [dict(r._mapping) for r in rows]


async def open_jobs(db: AsyncSession, domain: str, limit: int = 20) -> list[dict[str, Any]]:
    rows = await db.execute(
        text(
            "SELECT p.title, p.source_url, p.locations, p.workplace_type, p.country, p.posted_at "
            "FROM sourcing.domain_job_boards d "
            "JOIN sourcing.job_postings p ON p.board_id = d.board_id AND p.status = 'open' "
            "WHERE d.domain = :domain ORDER BY p.posted_at DESC NULLS LAST LIMIT :limit"
        ),
        {"domain": domain, "limit": limit},
    )
    return [dict(r._mapping) for r in rows]


async def signals(db: AsyncSession, domain: str, limit: int = 10) -> list[dict[str, Any]]:
    rows = await db.execute(
        text(
            "SELECT signal_type, title, event_date, created_at FROM sourcing.company_signals "
            "WHERE domain = :domain ORDER BY created_at DESC LIMIT :limit"
        ),
        {"domain": domain, "limit": limit},
    )
    return [dict(r._mapping) for r in rows]
