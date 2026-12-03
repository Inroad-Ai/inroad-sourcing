"""Read-only internal admin queries; no ordinary API router imports this module."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company_discovery_run import CompanyDiscoveryRun
from app.models.company_signal import CompanySignal
from app.models.people_run import PeopleRun
from app.models.person import Person
from app.models.research_run import ResearchRun
from app.models.signal_run import SignalRun
from app.models.signal_source import SignalSource


async def run_counts(
    db: AsyncSession, *, start_at: datetime, end_at: datetime
) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for name, model in (
        ("research", ResearchRun),
        ("discovery", CompanyDiscoveryRun),
        ("people", PeopleRun),
        ("signals", SignalRun),
    ):
        rows = await db.execute(
            select(model.status, func.count())
            .where(model.created_at >= start_at, model.created_at < end_at)
            .group_by(model.status)
        )
        result[name] = {str(status): int(count) for status, count in rows}
    return result


async def research_usage(
    db: AsyncSession, *, start_at: datetime, end_at: datetime
) -> list[tuple[datetime, dict[str, Any] | None, dict[str, Any] | None]]:
    rows = await db.execute(
        select(
            ResearchRun.created_at,
            ResearchRun.extraction_summary,
            ResearchRun.crawl_summary,
        ).where(ResearchRun.created_at >= start_at, ResearchRun.created_at < end_at)
    )
    return [(row[0], row[1], row[2]) for row in rows]


async def discovery_usage(
    db: AsyncSession, *, start_at: datetime, end_at: datetime
) -> list[tuple[datetime, dict[str, Any] | None]]:
    rows = await db.execute(
        select(CompanyDiscoveryRun.created_at, CompanyDiscoveryRun.result).where(
            CompanyDiscoveryRun.created_at >= start_at,
            CompanyDiscoveryRun.created_at < end_at,
        )
    )
    return [(row[0], row[1]) for row in rows]


async def failures(
    db: AsyncSession, *, before: tuple[datetime, UUID] | None, limit: int
) -> list[dict]:
    """Return one globally ordered failure feed, including partial collection runs."""

    def rows_for(kind: str, model, *, partial: bool = False):
        predicate = model.collection_status == "partial" if partial else model.status == "failed"
        return select(
            model.id.label("id"),
            literal(kind).label("kind"),
            model.domain.label("domain"),
            model.status.label("status"),
            model.error_code.label("error_code"),
            model.created_at.label("created_at"),
            model.completed_at.label("completed_at"),
        ).where(predicate)

    # Discovery runs deliberately have no domain; callers still receive their run id.
    discovery = select(
        CompanyDiscoveryRun.id.label("id"),
        literal("discovery").label("kind"),
        literal(None).label("domain"),
        CompanyDiscoveryRun.status.label("status"),
        CompanyDiscoveryRun.error_code.label("error_code"),
        CompanyDiscoveryRun.created_at.label("created_at"),
        CompanyDiscoveryRun.completed_at.label("completed_at"),
    ).where(CompanyDiscoveryRun.status == "failed")
    feed = union_all(
        rows_for("research", ResearchRun),
        discovery,
        rows_for("people", PeopleRun),
        rows_for("signals", SignalRun),
        rows_for("people", PeopleRun, partial=True),
        rows_for("signals", SignalRun, partial=True),
    ).subquery()
    query = select(feed).order_by(feed.c.created_at.desc(), feed.c.id.desc())
    if before:
        query = query.where(
            or_(
                feed.c.created_at < before[0],
                and_(feed.c.created_at == before[0], feed.c.id < before[1]),
            )
        )
    return [dict(row) for row in (await db.execute(query.limit(limit + 1))).mappings()]


async def source_page(
    db: AsyncSession,
    *,
    provider: str | None,
    failing: bool,
    before: tuple[datetime, UUID] | None,
    limit: int,
) -> list[SignalSource]:
    query = select(SignalSource).order_by(SignalSource.updated_at.desc(), SignalSource.id.desc())
    if provider:
        query = query.where(SignalSource.provider == provider)
    if failing:
        query = query.where(SignalSource.consecutive_failures > 0)
    if before:
        query = query.where(
            or_(
                SignalSource.updated_at < before[0],
                and_(SignalSource.updated_at == before[0], SignalSource.id < before[1]),
            )
        )
    return list((await db.execute(query.limit(limit + 1))).scalars())


async def source_rollup(db: AsyncSession) -> dict[str, int]:
    rows = await db.execute(
        select(SignalSource.provider, func.count()).group_by(SignalSource.provider)
    )
    return {str(provider): int(count) for provider, count in rows}


async def paused_source_count(db: AsyncSession) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(SignalSource)
            .where(SignalSource.paused_at.is_not(None))
        )
        or 0
    )


async def source_for_update(db: AsyncSession, *, source_id: UUID) -> SignalSource | None:
    statement = select(SignalSource).where(SignalSource.id == source_id).with_for_update()
    return await db.scalar(statement)


async def set_source_paused(db: AsyncSession, *, source: SignalSource, paused: bool) -> None:
    source.paused_at = datetime.now(UTC) if paused else None
    source.updated_at = datetime.now(UTC)
    await db.flush()


async def company_summary(
    db: AsyncSession, *, domain: str
) -> tuple[ResearchRun | None, list[ResearchRun], int, int]:
    runs = list(
        (
            await db.execute(
                select(ResearchRun)
                .where(ResearchRun.domain == domain)
                .order_by(ResearchRun.created_at.desc())
                .limit(10)
            )
        ).scalars()
    )
    people_count = int(
        await db.scalar(select(func.count()).select_from(Person).where(Person.domain == domain))
        or 0
    )
    signals_count = int(
        await db.scalar(
            select(func.count()).select_from(CompanySignal).where(CompanySignal.domain == domain)
        )
        or 0
    )
    return (runs[0] if runs else None), runs, people_count, signals_count


async def research_run(db: AsyncSession, *, run_id: UUID) -> ResearchRun | None:
    return await db.scalar(select(ResearchRun).where(ResearchRun.id == run_id))
