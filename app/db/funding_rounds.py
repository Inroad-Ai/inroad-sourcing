"""The funding index (app/models/funding_round.py): reading funding signals
into rounds, and reading rounds back with the open roles of each company.
Public data only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.funding import MERGE_WINDOW, DateBasis, RoundFacts, same_round
from app.domain.investors import BY_SLUG
from app.domain.signal_lifecycle import SignalLifecycleStatus
from app.models.company_signal import CompanySignal as Signal
from app.models.domain_job_board import DomainJobBoard
from app.models.funding_round import FundingIndexProgress, FundingRound, FundingRoundSource
from app.models.job_posting import JobPosting
from app.models.portfolio import PortfolioEntry
from app.models.signal_source_item import SignalSourceItem as Item
from app.models.signal_source_revision import SignalSourceRevision as Revision

FUNDING = "funding"
# How a portfolio entry is named as a round's source.
PORTFOLIO_PROVIDER = "investor_portfolio"
_BASIS_RANK = {DateBasis.EVENT_DATE: 0, DateBasis.PUBLICATION: 1, DateBasis.OBSERVED: 2}


@dataclass(frozen=True)
class FundingSignalRow:
    id: UUID
    domain: str
    title: str
    description: str | None
    matched_alias: str | None
    event_date: date | None
    published_at: datetime | None
    first_observed_at: datetime
    created_at: datetime


async def progress(db: AsyncSession, *, name: str) -> tuple[datetime, UUID] | None:
    row = await db.get(FundingIndexProgress, name)
    return (row.position_at, row.position_id) if row else None


async def save_progress(db: AsyncSession, *, name: str, position: tuple[datetime, UUID]) -> None:
    values = {"position_at": position[0], "position_id": position[1], "updated_at": func.now()}
    await db.execute(
        insert(FundingIndexProgress)
        .values(name=name, **values)
        .on_conflict_do_update(index_elements=[FundingIndexProgress.name], set_=values)
    )


async def funding_signals_after(
    db: AsyncSession, *, after: tuple[datetime, UUID] | None, limit: int
) -> list[FundingSignalRow]:
    """Active funding signals written after `after`, oldest first."""
    query = (
        select(
            Signal.id,
            Signal.domain,
            Signal.title,
            Signal.description,
            Signal.matched_alias,
            Signal.event_date,
            Revision.published_at,
            Signal.first_observed_at,
            Signal.created_at,
        )
        .join(Revision, Revision.id == Signal.current_revision_id)
        .where(
            Signal.signal_type == FUNDING,
            Signal.lifecycle_status == SignalLifecycleStatus.ACTIVE.value,
        )
    )
    if after is not None:
        query = query.where(tuple_(Signal.created_at, Signal.id) > tuple_(*after))
    query = query.order_by(Signal.created_at, Signal.id).limit(limit)
    return [FundingSignalRow(**row._asdict()) for row in await db.execute(query)]


async def record(
    db: AsyncSession,
    *,
    signal_id: UUID | None = None,
    portfolio_entry_id: UUID | None = None,
    domain: str,
    company_name: str | None,
    facts: RoundFacts,
    announced_on: date,
    basis: DateBasis,
) -> UUID:
    """Adds the report - a funding signal or a company new to an investor's
    portfolio, exactly one - to the round it reports, or starts one. A report
    already recorded keeps its round. Returns the round's id."""
    if (signal_id is None) == (portfolio_entry_id is None):
        raise ValueError("a round's report is a signal or a portfolio entry")
    key = (
        FundingRoundSource.signal_id == signal_id
        if signal_id is not None
        else FundingRoundSource.portfolio_entry_id == portfolio_entry_id
    )
    existing = await db.scalar(select(FundingRoundSource.round_id).where(key))
    if existing is not None:
        return existing
    candidates = (
        await db.execute(
            select(FundingRound)
            .where(
                FundingRound.domain == domain,
                FundingRound.announced_on.between(
                    announced_on - MERGE_WINDOW, announced_on + MERGE_WINDOW
                ),
            )
            .order_by(func.abs(FundingRound.announced_on - announced_on), FundingRound.id)
            .with_for_update()
        )
    ).scalars()
    match = next(
        (
            row
            for row in candidates
            if same_round(row.announced_on, row.amount_usd, announced_on, facts.amount_usd)
        ),
        None,
    )
    if match is None:
        inserted = await db.scalar(
            insert(FundingRound)
            .values(
                domain=domain,
                company_name=company_name,
                stage=facts.stage,
                amount_usd=facts.amount_usd,
                announced_on=announced_on,
                date_basis=basis.value,
            )
            .returning(FundingRound.id)
        )
        assert inserted is not None
        round_id: UUID = inserted
    else:
        round_id = match.id
        changes: dict[str, Any] = {"updated_at": func.now()}
        if match.stage is None and facts.stage:
            changes["stage"] = facts.stage
        if match.amount_usd is None and facts.amount_usd:
            changes["amount_usd"] = facts.amount_usd
        if match.company_name is None and company_name:
            changes["company_name"] = company_name
        # A better-dated report wins; between equally dated ones, the earliest,
        # since a round happens no later than its first report.
        if (_BASIS_RANK[basis], announced_on) < (
            _BASIS_RANK[DateBasis(match.date_basis)],
            match.announced_on,
        ):
            changes.update(announced_on=announced_on, date_basis=basis.value)
        await db.execute(update(FundingRound).where(FundingRound.id == round_id).values(**changes))
    await db.execute(
        insert(FundingRoundSource)
        .values(round_id=round_id, signal_id=signal_id, portfolio_entry_id=portfolio_entry_id)
        .on_conflict_do_nothing()
    )
    return round_id


@dataclass(frozen=True)
class RoundRow:
    id: UUID
    domain: str
    company_name: str | None
    stage: str | None
    amount_usd: int | None
    announced_on: date
    date_basis: str


@dataclass(frozen=True)
class RoundSourceRow:
    round_id: UUID
    signal_id: UUID | None
    provider: str
    url: str
    title: str


def has_active_source() -> Any:
    """An active signal, or a portfolio entry still on the investor's page."""
    by_signal = exists(
        select(FundingRoundSource.id)
        .join(Signal, Signal.id == FundingRoundSource.signal_id)
        .where(
            FundingRoundSource.round_id == FundingRound.id,
            Signal.lifecycle_status == SignalLifecycleStatus.ACTIVE.value,
        )
    )
    by_portfolio = exists(
        select(FundingRoundSource.id)
        .join(PortfolioEntry, PortfolioEntry.id == FundingRoundSource.portfolio_entry_id)
        .where(FundingRoundSource.round_id == FundingRound.id, PortfolioEntry.gone_at.is_(None))
    )
    return or_(by_signal, by_portfolio)


async def list_rounds(
    db: AsyncSession,
    *,
    since: date,
    after: tuple[date, UUID] | None,
    limit: int,
    domains: list[str] | None = None,
) -> list[RoundRow]:
    """Rounds announced on or after `since`, newest first, that an active
    signal still reports (an invalidated report takes its round with it)."""
    query = select(
        FundingRound.id,
        FundingRound.domain,
        FundingRound.company_name,
        FundingRound.stage,
        FundingRound.amount_usd,
        FundingRound.announced_on,
        FundingRound.date_basis,
    ).where(FundingRound.announced_on >= since, has_active_source())
    if domains:
        query = query.where(FundingRound.domain.in_(domains))
    if after is not None:
        query = query.where(tuple_(FundingRound.announced_on, FundingRound.id) < tuple_(*after))
    query = query.order_by(FundingRound.announced_on.desc(), FundingRound.id.desc()).limit(limit)
    return [RoundRow(**row._asdict()) for row in await db.execute(query)]


async def sources_for(db: AsyncSession, *, round_ids: list[UUID]) -> list[RoundSourceRow]:
    if not round_ids:
        return []
    query = (
        select(
            FundingRoundSource.round_id,
            Signal.id.label("signal_id"),
            Item.provider,
            Item.normalized_url.label("url"),
            Signal.title,
        )
        .join(Signal, Signal.id == FundingRoundSource.signal_id)
        .join(Item, Item.id == Signal.source_item_id)
        .where(
            FundingRoundSource.round_id.in_(round_ids),
            Signal.lifecycle_status == SignalLifecycleStatus.ACTIVE.value,
        )
        .order_by(FundingRoundSource.round_id, Signal.first_observed_at)
    )
    found = [RoundSourceRow(**row._asdict()) for row in await db.execute(query)]
    entries = await db.execute(
        select(FundingRoundSource.round_id, PortfolioEntry.investor_slug)
        .join(PortfolioEntry, PortfolioEntry.id == FundingRoundSource.portfolio_entry_id)
        .where(FundingRoundSource.round_id.in_(round_ids), PortfolioEntry.gone_at.is_(None))
    )
    for round_id, slug in entries.all():
        investor = BY_SLUG.get(slug)
        if investor is not None:
            found.append(
                RoundSourceRow(
                    round_id=round_id,
                    signal_id=None,
                    provider=PORTFOLIO_PROVIDER,
                    url=investor.portfolio_url,
                    title=f"New to {investor.name}'s portfolio",
                )
            )
    return found


@dataclass(frozen=True)
class OpenRoleRow:
    domain: str
    title: str
    source_url: str
    locations: list[str]
    country: str | None
    workplace_type: str | None
    employment_type: str | None
    posted_at: datetime | None


async def open_roles(db: AsyncSession, *, domains: list[str], per_domain: int) -> list[OpenRoleRow]:
    """Open postings on each domain's linked boards, newest sighting first,
    at most `per_domain` each."""
    if not domains:
        return []
    ranked = (
        select(
            DomainJobBoard.domain,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.locations,
            JobPosting.country,
            JobPosting.workplace_type,
            JobPosting.employment_type,
            JobPosting.posted_at,
            func.row_number()
            .over(
                partition_by=DomainJobBoard.domain,
                order_by=(JobPosting.last_seen_at.desc(), JobPosting.title),
            )
            .label("rank"),
        )
        .join(JobPosting, JobPosting.board_id == DomainJobBoard.board_id)
        .where(and_(DomainJobBoard.domain.in_(domains), JobPosting.status == "open"))
        .subquery()
    )
    query = (
        select(*(column for column in ranked.c if column.name != "rank"))
        .where(ranked.c.rank <= per_domain)
        .order_by(ranked.c.domain, ranked.c.rank)
    )
    return [OpenRoleRow(**row._asdict()) for row in await db.execute(query)]
