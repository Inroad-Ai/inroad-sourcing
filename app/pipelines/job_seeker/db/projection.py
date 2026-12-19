"""Reads that feed the projection: the tables sourcing already keeps, read in
keyset order from a saved position. Read only; the evidence is written by
db/evidence.py."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.register_discovery import RegisterDiscovery
from app.pipelines.job_seeker.core.evidence import countries_of

_EPOCH = (datetime(1970, 1, 1, tzinfo=UTC), UUID(int=0))

# Open postings on boards tied to exactly one domain (a shared board could
# misattribute a company's openings), oldest sighting first.
_OPEN_ROLES = text(
    """
    SELECT p.id, p.title, p.source_url, p.locations, p.workplace_type, p.country,
           p.posted_at, p.last_seen_at, d.domain, b.provider
    FROM sourcing.job_postings p
    JOIN sourcing.job_boards b ON b.id = p.board_id
    JOIN sourcing.domain_job_boards d ON d.board_id = p.board_id
    WHERE p.status = 'open'
      AND (p.last_seen_at, p.id) > (:at, :id)
      AND NOT EXISTS (
        SELECT 1 FROM sourcing.domain_job_boards d2
        WHERE d2.board_id = d.board_id AND d2.domain <> d.domain)
    ORDER BY p.last_seen_at, p.id
    LIMIT :limit
    """
)

# Postings of the given boards, for when a board's owners changed: open ones
# on a board that now has one owner, and every posting of a shared board.
_BOARD_ROLES = text(
    """
    SELECT p.id, p.title, p.source_url, p.locations, p.workplace_type, p.country,
           p.posted_at, p.last_seen_at, d.domain, b.provider,
           (SELECT count(*) FROM sourcing.domain_job_boards d2
            WHERE d2.board_id = p.board_id) AS owners
    FROM sourcing.job_postings p
    JOIN sourcing.job_boards b ON b.id = p.board_id
    JOIN sourcing.domain_job_boards d ON d.board_id = p.board_id
    WHERE p.board_id = ANY(:boards) AND p.status = 'open'
    """
)

# Associations in the order they were made: each may change a board's owners.
_OWNERS = text(
    """
    SELECT board_id AS id, first_discovered_at AS at
    FROM sourcing.domain_job_boards
    WHERE (first_discovered_at, board_id) > (:at, :id)
    ORDER BY first_discovered_at, board_id
    LIMIT :limit
    """
)

_CLOSED_ROLES = text(
    """
    SELECT p.id, p.closed_at AS at
    FROM sourcing.job_postings p
    WHERE p.status = 'closed' AND (p.closed_at, p.id) > (:at, :id)
    ORDER BY p.closed_at, p.id
    LIMIT :limit
    """
)

# `touched_at` is the latest of the signal's own change times, so a signal
# that was invalidated (lifecycle) is read again, not only one re-observed.
_SIGNALS = text(
    """
    SELECT * FROM (
      SELECT s.id, s.domain, s.signal_type, s.title, s.description, s.lifecycle_status,
             s.event_date, s.first_observed_at, s.last_observed_at, i.provider,
             i.normalized_url,
             GREATEST(s.updated_at, s.lifecycle_changed_at) AS touched_at
      FROM sourcing.company_signals s
      JOIN sourcing.signal_source_items i ON i.id = s.source_item_id
      WHERE s.signal_type IN ('hiring_announcement', 'funding')
    ) t
    WHERE (t.touched_at, t.id) > (:at, :id)
    ORDER BY t.touched_at, t.id
    LIMIT :limit
    """
)


def start() -> tuple[datetime, UUID]:
    return _EPOCH


async def open_roles(
    db: AsyncSession, after: tuple[datetime, UUID], limit: int
) -> list[dict[str, Any]]:
    rows = await db.execute(_OPEN_ROLES, {"at": after[0], "id": after[1], "limit": limit})
    return [dict(r._mapping) for r in rows]


async def owner_changes(
    db: AsyncSession, after: tuple[datetime, UUID], limit: int
) -> list[dict[str, Any]]:
    rows = await db.execute(_OWNERS, {"at": after[0], "id": after[1], "limit": limit})
    return [dict(r._mapping) for r in rows]


async def board_roles(db: AsyncSession, boards: list[UUID]) -> list[dict[str, Any]]:
    if not boards:
        return []
    rows = await db.execute(_BOARD_ROLES, {"boards": boards})
    return [dict(r._mapping) for r in rows]


async def closed_roles(
    db: AsyncSession, after: tuple[datetime, UUID], limit: int
) -> list[dict[str, Any]]:
    rows = await db.execute(_CLOSED_ROLES, {"at": after[0], "id": after[1], "limit": limit})
    return [dict(r._mapping) for r in rows]


async def signals(
    db: AsyncSession, after: tuple[datetime, UUID], limit: int
) -> list[dict[str, Any]]:
    rows = await db.execute(_SIGNALS, {"at": after[0], "id": after[1], "limit": limit})
    return [dict(r._mapping) for r in rows]


async def countries_by_domain(db: AsyncSession, domains: list[str]) -> dict[str, tuple[str, ...]]:
    """The countries the register leads for each domain name. A lead's country
    is where the company is registered, which is the best public hint of where
    its evidence applies; none known means none claimed."""
    if not domains:
        return {}
    rows = await db.execute(
        select(RegisterDiscovery.domain, RegisterDiscovery.country).where(
            RegisterDiscovery.domain.in_(domains)
        )
    )
    found: dict[str, list[str]] = {}
    for domain, country in rows:
        if domain:
            found.setdefault(domain, []).append(country)
    return {
        domain: countries_of(*values) for domain, values in found.items() if countries_of(*values)
    }
