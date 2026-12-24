"""Keeps the opportunity index in step with the tables sourcing already keeps.

Four projections, each read in keyset order from its own saved position
(re-reading a window behind it, since rows can commit out of order), a batch
per transaction, so a run that stops anywhere goes on where it left off and
repeating a batch changes nothing (evidence is keyed by its source's own id):

- open_roles: open postings on boards with one proven domain become
  `open_role` evidence.
- owner_changes: a board that gains its first domain has its openings
  indexed; one that gains a second has them expired.
- closed_roles: postings that closed expire the evidence made for them.
- signals: active hiring and funding signals become evidence; invalidated ones
  expire it.

Then evidence past its freshness is expired and old expired rows are removed.
One run at a time, under a Postgres advisory lock.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.pipelines.job_seeker.core import policy
from app.pipelines.job_seeker.core.evidence import EvidenceIn
from app.pipelines.job_seeker.core.projectors import posting_evidence, signal_evidence
from app.pipelines.job_seeker.db import evidence as evidence_db
from app.pipelines.job_seeker.db import projection as projection_db

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]
Position = tuple[datetime, UUID]
_LOWEST = UUID(int=0)


async def _batches(
    session_factory: SessionFactory,
    name: str,
    *,
    read: Callable[[AsyncSession, Position, int], Awaitable[list[dict[str, Any]]]],
    position_of: Callable[[dict[str, Any]], Position],
    apply: Callable[[AsyncSession, list[dict[str, Any]]], Awaitable[int]],
    deadline: float,
    batch_size: int,
) -> int:
    """Reads and applies batches until the source is caught up or the run's
    time is used. Returns how many rows were read."""
    total = 0
    async with session_factory() as db:
        saved = await evidence_db.get_position(db, name)
    # Re-read a window behind the saved position (policy.PROJECT_LOOKBACK);
    # repeating a row changes nothing.
    after = (saved[0] - policy.PROJECT_LOOKBACK, _LOWEST) if saved else projection_db.start()
    while time.monotonic() < deadline:
        async with session_factory() as db:
            rows = await read(db, after, batch_size)
            if not rows:
                return total
            await apply(db, rows)
            after = position_of(rows[-1])
            # Never moves back: the window behind it is re-read anyway.
            if saved is None or after > saved:
                saved = after
                await evidence_db.set_position(db, name, *after)
            await db.commit()
        total += len(rows)
        if len(rows) < batch_size:
            return total
    return total


async def _apply_open_roles(db: AsyncSession, rows: list[dict[str, Any]]) -> int:
    items = [e for row in rows if (e := posting_evidence(row))]
    return await evidence_db.upsert_many(db, items)


async def _apply_owner_changes(db: AsyncSession, rows: list[dict[str, Any]]) -> int:
    """A board that gained its first owner has its openings indexed; one that
    gained a second has them expired (they could be either company's)."""
    postings = await projection_db.board_roles(db, sorted({r["id"] for r in rows}))
    single = [e for p in postings if p["owners"] == 1 and (e := posting_evidence(p))]
    shared = sorted({str(p["id"]) for p in postings if p["owners"] > 1})
    await evidence_db.expire_refs(db, source_like="ats:%", external_refs=shared)
    return await evidence_db.upsert_many(db, single)


async def _apply_closed_roles(db: AsyncSession, rows: list[dict[str, Any]]) -> int:
    return await evidence_db.expire_refs(
        db, source_like="ats:%", external_refs=[str(r["id"]) for r in rows]
    )


async def _apply_signals(db: AsyncSession, rows: list[dict[str, Any]]) -> int:
    countries = await projection_db.countries_by_domain(
        db, sorted({str(r["domain"]).lower() for r in rows if r.get("domain")})
    )
    items: list[EvidenceIn] = []
    gone: list[str] = []
    for row in rows:
        item = signal_evidence(row, countries=countries.get(str(row["domain"]).lower(), ()))
        if item is None:
            gone.append(str(row["id"]))
        else:
            items.append(item)
    stored = await evidence_db.upsert_many(db, items)
    await evidence_db.expire_refs(db, source_like="signal:%", external_refs=gone)
    return stored


async def run(
    session_factory: SessionFactory,
    *,
    budget_seconds: float = policy.PROJECT_RUN_BUDGET_SECONDS,
    batch_size: int = policy.PROJECT_BATCH_SIZE,
) -> dict[str, int]:
    """One projection run. Safe to start at any time and to stop at any point."""
    async with session_factory() as lock:
        if not await evidence_db.try_lock(lock):
            logger.info("opportunity_index.already_running")
            return {"skipped": 1}
        try:
            return await _run(session_factory, budget_seconds, batch_size)
        finally:
            await evidence_db.unlock(lock)


async def _run(
    session_factory: SessionFactory, budget_seconds: float, batch_size: int
) -> dict[str, int]:
    deadline = time.monotonic() + budget_seconds
    stats: dict[str, int] = {}
    stats["open_roles"] = await _batches(
        session_factory,
        "open_roles",
        read=projection_db.open_roles,
        position_of=lambda r: (r["last_seen_at"], r["id"]),
        apply=_apply_open_roles,
        deadline=deadline,
        batch_size=batch_size,
    )
    stats["owner_changes"] = await _batches(
        session_factory,
        "owner_changes",
        read=projection_db.owner_changes,
        position_of=lambda r: (r["at"], r["id"]),
        apply=_apply_owner_changes,
        deadline=deadline,
        batch_size=batch_size,
    )
    stats["closed_roles"] = await _batches(
        session_factory,
        "closed_roles",
        read=projection_db.closed_roles,
        position_of=lambda r: (r["at"], r["id"]),
        apply=_apply_closed_roles,
        deadline=deadline,
        batch_size=batch_size,
    )
    stats["signals"] = await _batches(
        session_factory,
        "signals",
        read=projection_db.signals,
        position_of=lambda r: (r["touched_at"], r["id"]),
        apply=_apply_signals,
        deadline=deadline,
        batch_size=batch_size,
    )
    now = datetime.now(UTC)
    async with session_factory() as db:
        stats["expired"] = await evidence_db.expire_stale(db, now=now)
        stats["purged"] = await evidence_db.purge_expired(db, before=now - policy.EXPIRED_KEPT_FOR)
        await db.commit()
    logger.info("opportunity_index.projected", extra={"extra_fields": stats})
    return stats
