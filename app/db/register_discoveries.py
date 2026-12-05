from __future__ import annotations

import uuid
from dataclasses import asdict
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.register_discovery import RegisterEntry
from app.models.register_discovery import RegisterDiscovery

_CHUNK = 1000  # 7 columns per row stays far under asyncpg's bind limit


async def insert_batch(db: AsyncSession, entries: list[RegisterEntry]) -> int:
    """New leads only; a repeat of (source, external_id) is skipped.
    Returns how many rows were new. Does not commit."""
    inserted = 0
    for start in range(0, len(entries), _CHUNK):
        values = [asdict(e) for e in entries[start : start + _CHUNK]]
        stmt = (
            pg_insert(RegisterDiscovery)
            .values(values)
            .on_conflict_do_nothing(constraint="register_discoveries_source_ext_key")
            .returning(RegisterDiscovery.id)
        )
        inserted += len((await db.execute(stmt)).all())
    return inserted


async def count_source(db: AsyncSession, source: str) -> int:
    stmt = (
        select(func.count())
        .select_from(RegisterDiscovery)
        .where(RegisterDiscovery.source == source)
    )
    return int(await db.scalar(stmt) or 0)


async def refresh_raw_data(db: AsyncSession, entries: list[RegisterEntry]) -> int:
    """Updates raw_data on existing rows when it changed. Never inserts or deletes."""
    changed = 0
    for entry in entries:
        stmt = (
            update(RegisterDiscovery)
            .where(
                RegisterDiscovery.source == entry.source,
                RegisterDiscovery.external_id == entry.external_id,
                RegisterDiscovery.raw_data != entry.raw_data,
            )
            .values(raw_data=entry.raw_data)
            .returning(RegisterDiscovery.external_id)
        )
        changed += len((await db.scalars(stmt)).all())
    await db.commit()
    return changed


async def existing_external_ids(db: AsyncSession, source: str, external_ids: list[str]) -> set[str]:
    if not external_ids:
        return set()
    stmt = select(RegisterDiscovery.external_id).where(
        RegisterDiscovery.source == source, RegisterDiscovery.external_id.in_(external_ids)
    )
    return set((await db.scalars(stmt)).all())


async def claim_unprocessed(db: AsyncSession, source: str, limit: int) -> list[RegisterDiscovery]:
    """Oldest unprocessed rows of one source. SKIP LOCKED keeps two workers
    from claiming the same row."""
    stmt = (
        select(RegisterDiscovery)
        .where(RegisterDiscovery.processed.is_(False), RegisterDiscovery.source == source)
        .order_by(RegisterDiscovery.discovered_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list((await db.scalars(stmt)).all())


async def claim_unprocessed_any(db: AsyncSession, limit: int) -> list[RegisterDiscovery]:
    """Oldest unprocessed rows across every source."""
    stmt = (
        select(RegisterDiscovery)
        .where(RegisterDiscovery.processed.is_(False))
        .order_by(RegisterDiscovery.discovered_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list((await db.scalars(stmt)).all())


async def resolved_leads(db: AsyncSession, limit: int) -> list[tuple[str, str]]:
    """(domain, company name) of the newest leads that have a domain."""
    stmt = (
        select(RegisterDiscovery.domain, RegisterDiscovery.company_name)
        .where(RegisterDiscovery.domain.is_not(None))
        .order_by(RegisterDiscovery.discovered_at.desc())
        .limit(limit)
    )
    return [(domain, name) for domain, name in (await db.execute(stmt)).all() if domain]


async def feed(
    db: AsyncSession, *, source: str, since: datetime, limit: int
) -> list[RegisterDiscovery]:
    """Newest leads of one source that have a resolved domain."""
    stmt = (
        select(RegisterDiscovery)
        .where(
            RegisterDiscovery.source == source,
            RegisterDiscovery.domain.is_not(None),
            RegisterDiscovery.discovered_at >= since,
        )
        .order_by(RegisterDiscovery.discovered_at.desc())
        .limit(limit)
    )
    return list((await db.scalars(stmt)).all())


async def mark_processed(db: AsyncSession, id: uuid.UUID, domain: str | None) -> None:
    await db.execute(
        update(RegisterDiscovery)
        .where(RegisterDiscovery.id == id)
        .values(processed=True, processed_at=func.now(), domain=domain)
    )
