"""Investor portfolio entries and read progress (app/models/portfolio.py)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.discovery.portfolio_page import PortfolioEntry as ReadEntry
from app.models.portfolio import InvestorRead, PortfolioEntry

# A company is gone only when two complete reads this far apart both lack it.
GONE_AFTER = timedelta(days=6)


@dataclass(frozen=True)
class ReadResult:
    baseline: bool  # this was the investor's first read
    added: list[tuple[UUID, str, str | None]]  # (entry id, domain, name) new after the baseline
    seen: int
    missing: int
    gone: int


async def last_read(db: AsyncSession, *, slug: str) -> InvestorRead | None:
    return await db.get(InvestorRead, slug)


async def apply_read(
    db: AsyncSession, *, slug: str, entries: Sequence[ReadEntry], now: datetime
) -> ReadResult:
    state = await db.get(InvestorRead, slug, with_for_update=True)
    baseline = state is None
    stored = {
        row.domain: row
        for row in (
            await db.execute(select(PortfolioEntry).where(PortfolioEntry.investor_slug == slug))
        ).scalars()
    }
    added: list[tuple[UUID, str, str | None]] = []
    for entry in entries:
        row = stored.get(entry.domain)
        if row is not None:
            row.last_seen_at = now
            row.missing_since = None
            row.gone_at = None
            row.name = row.name or entry.name
            continue
        entry_id = await db.scalar(
            insert(PortfolioEntry)
            .values(
                investor_slug=slug,
                domain=entry.domain,
                name=entry.name,
                url=entry.url,
                baseline=baseline,
                first_seen_at=now,
                last_seen_at=now,
            )
            .on_conflict_do_nothing(constraint="portfolio_entries_investor_domain_key")
            .returning(PortfolioEntry.id)
        )
        if entry_id is not None and not baseline:
            added.append((entry_id, entry.domain, entry.name))
    seen = {entry.domain for entry in entries}
    missing = gone = 0
    for domain, row in stored.items():
        if domain in seen or row.gone_at is not None:
            continue
        if row.missing_since is None:
            row.missing_since = now
            missing += 1
        elif now - row.missing_since >= GONE_AFTER:
            row.gone_at = now
            gone += 1
    values = {"last_read_at": now, "last_outcome": "complete", "last_entries": len(entries)}
    await db.execute(
        insert(InvestorRead)
        .values(investor_slug=slug, first_read_at=now, **values)
        .on_conflict_do_update(index_elements=[InvestorRead.investor_slug], set_=values)
    )
    return ReadResult(baseline, added, len(entries), missing, gone)


async def record_failed_read(db: AsyncSession, *, slug: str, outcome: str, now: datetime) -> None:
    """A read that failed or looked broken: nothing about entries changes."""
    values = {"last_read_at": now, "last_outcome": outcome}
    await db.execute(
        insert(InvestorRead)
        .values(investor_slug=slug, first_read_at=now, last_entries=0, **values)
        .on_conflict_do_update(index_elements=[InvestorRead.investor_slug], set_=values)
    )


async def domains_to_check(db: AsyncSession, *, limit: int) -> list[str]:
    """Companies whose home and careers pages have not been read yet, the
    ones found most recently first (new investments before the backfill)."""
    query = (
        select(PortfolioEntry.domain)
        .where(PortfolioEntry.boards_checked_at.is_(None), PortfolioEntry.gone_at.is_(None))
        .group_by(PortfolioEntry.domain)
        .order_by(func.max(PortfolioEntry.first_seen_at).desc(), PortfolioEntry.domain)
        .limit(limit)
    )
    return list((await db.execute(query)).scalars())


async def mark_checked(
    db: AsyncSession, *, domain: str, boards: int, now: datetime, site_domain: str | None = None
) -> None:
    await db.execute(
        update(PortfolioEntry)
        .where(PortfolioEntry.domain == domain)
        .values(boards_checked_at=now, boards_found=boards, site_domain=site_domain)
    )


async def backers(db: AsyncSession, *, domains: Sequence[str]) -> dict[str, list[str]]:
    """Investor slugs that list each domain now, by the domain they list or
    the one it redirects to."""
    if not domains:
        return {}
    wanted = list(domains)
    rows = await db.execute(
        select(PortfolioEntry.domain, PortfolioEntry.site_domain, PortfolioEntry.investor_slug)
        .where(
            or_(PortfolioEntry.domain.in_(wanted), PortfolioEntry.site_domain.in_(wanted)),
            PortfolioEntry.gone_at.is_(None),
        )
        .order_by(PortfolioEntry.investor_slug)
    )
    found: dict[str, list[str]] = {}
    for domain, site_domain, slug in rows.all():
        for key in {d for d in (domain, site_domain) if d} & set(wanted):
            if slug not in found.setdefault(key, []):
                found[key].append(slug)
    return found
