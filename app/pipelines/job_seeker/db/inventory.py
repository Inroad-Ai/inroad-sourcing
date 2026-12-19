"""What the opportunity index is built from, counted: the inputs a coverage
report sets beside the index itself. Read only."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_POSTINGS = text(
    """
    WITH owners AS (
      SELECT board_id, count(DISTINCT domain) AS n FROM sourcing.domain_job_boards GROUP BY 1
    )
    SELECT
      count(*) FILTER (WHERE p.status = 'open')::int AS open,
      count(*) FILTER (WHERE p.status = 'open' AND p.last_seen_at > :fresh_after)::int
        AS open_fresh,
      count(*) FILTER (WHERE p.status = 'open' AND o.n = 1)::int AS open_single_owner,
      count(*) FILTER (WHERE p.status = 'open' AND o.n = 1 AND p.last_seen_at > :fresh_after)::int
        AS open_single_owner_fresh,
      count(*) FILTER (WHERE p.status = 'open' AND o.n IS NULL)::int AS open_no_owner,
      count(*) FILTER (WHERE p.status = 'open' AND o.n > 1)::int AS open_shared_owner
    FROM sourcing.job_postings p
    LEFT JOIN owners o ON o.board_id = p.board_id
    """
)

_BOARDS = text(
    """
    SELECT
      (SELECT count(*) FROM sourcing.job_boards)::int AS boards,
      (SELECT count(DISTINCT board_id) FROM sourcing.domain_job_boards)::int AS boards_with_domain,
      (SELECT count(DISTINCT domain) FROM sourcing.domain_job_boards)::int AS domains_with_board,
      (SELECT count(*) FROM sourcing.ats_boards)::int AS probed_boards
    """
)

_SIGNALS = text(
    """
    SELECT s.signal_type, i.provider, s.lifecycle_status AS status, count(*)::int AS n
    FROM sourcing.company_signals s
    JOIN sourcing.signal_source_items i ON i.id = s.source_item_id
    GROUP BY 1, 2, 3
    ORDER BY 1, 2, 3
    """
)

_LEADS = text(
    """
    SELECT source, count(*)::int AS leads, count(domain)::int AS with_domain,
           count(*) FILTER (WHERE processed_at IS NOT NULL)::int AS processed
    FROM sourcing.register_discoveries
    GROUP BY 1
    ORDER BY 2 DESC
    """
)

_LEAD_COUNTRIES = text(
    """
    SELECT coalesce(country, '') AS country, count(*)::int AS leads,
           count(domain)::int AS with_domain
    FROM sourcing.register_discoveries
    GROUP BY 1
    ORDER BY 3 DESC, 2 DESC
    """
)

_RESEARCH = text(
    """
    SELECT status, count(*)::int AS n FROM sourcing.research_runs GROUP BY 1 ORDER BY 1
    """
)


async def _rows(db: AsyncSession, statement: Any, **params: Any) -> list[dict[str, Any]]:
    return [dict(r._mapping) for r in await db.execute(statement, params)]


async def upstream(db: AsyncSession, *, fresh_after: datetime) -> dict[str, Any]:
    (postings,) = await _rows(db, _POSTINGS, fresh_after=fresh_after)
    (boards,) = await _rows(db, _BOARDS)
    return {
        "postings": postings,
        "boards": boards,
        "signals": await _rows(db, _SIGNALS),
        "leads_by_source": await _rows(db, _LEADS),
        "leads_by_country": await _rows(db, _LEAD_COUNTRIES),
        "research_runs": await _rows(db, _RESEARCH),
    }
