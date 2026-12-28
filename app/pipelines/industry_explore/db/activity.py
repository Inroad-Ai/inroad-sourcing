"""Read-only counts and events for a set of companies, from tables other
features fill: funding_rounds (the funding index, repeated reports already
merged into one round) and job_postings on each domain's linked boards."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.funding_rounds import has_active_source
from app.models.domain_job_board import DomainJobBoard
from app.models.funding_round import FundingRound
from app.models.job_posting import JobPosting
from app.pipelines.industry_explore.core import facts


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
class PostRow:
    domain: str
    title: str
    source_url: str
    description: str | None
    seen_from: datetime


async def rounds(db: AsyncSession, *, domains: Sequence[str], since: date) -> list[RoundRow]:
    """Rounds since `since` that an active report still backs."""
    if not domains:
        return []
    rows = await db.execute(
        select(
            FundingRound.id,
            FundingRound.domain,
            FundingRound.company_name,
            FundingRound.stage,
            FundingRound.amount_usd,
            FundingRound.announced_on,
            FundingRound.date_basis,
        )
        .where(
            FundingRound.domain.in_(domains),
            FundingRound.announced_on >= since,
            has_active_source(),
        )
        .order_by(FundingRound.announced_on.desc())
    )
    return [RoundRow(**row._asdict()) for row in rows]


async def all_rounds(
    db: AsyncSession, *, domains: Sequence[str]
) -> dict[str, list[facts.RoundFact]]:
    """Every backed round for each domain, newest first, for the latest-money
    fact on a company card. Unlike `rounds`, it has no date floor, so a round
    from any year still counts as the company's money."""
    if not domains:
        return {}
    rows = await db.execute(
        select(
            FundingRound.domain,
            FundingRound.announced_on,
            FundingRound.amount_usd,
            FundingRound.stage,
        )
        .where(FundingRound.domain.in_(list(domains)), has_active_source())
        .order_by(FundingRound.domain, FundingRound.announced_on.desc())
    )
    found: dict[str, list[facts.RoundFact]] = {}
    for domain, announced_on, amount_usd, stage in rows:
        found.setdefault(domain, []).append(
            facts.RoundFact(announced_on=announced_on, amount_usd=amount_usd, stage=stage)
        )
    return found


async def recent_posts(
    db: AsyncSession, *, domains: Sequence[str], since: datetime, per_domain: int
) -> list[PostRow]:
    """Open posts first seen (or posted) since `since`, newest first, at most
    `per_domain` each."""
    if not domains:
        return []
    seen_from = func.coalesce(JobPosting.posted_at, JobPosting.first_seen_at)
    ranked = (
        select(
            DomainJobBoard.domain,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.description_text.label("description"),
            seen_from.label("seen_from"),
            func.row_number()
            .over(partition_by=DomainJobBoard.domain, order_by=seen_from.desc())
            .label("rank"),
        )
        .join(JobPosting, JobPosting.board_id == DomainJobBoard.board_id)
        .where(
            DomainJobBoard.domain.in_(domains),
            JobPosting.status == "open",
            seen_from >= since,
        )
        .subquery()
    )
    rows = await db.execute(
        select(
            ranked.c.domain,
            ranked.c.title,
            ranked.c.source_url,
            ranked.c.description,
            ranked.c.seen_from,
        )
        .where(ranked.c.rank <= per_domain)
        .order_by(ranked.c.domain, ranked.c.rank)
    )
    return [PostRow(**row._asdict()) for row in rows]


async def post_counts(
    db: AsyncSession, *, domains: Sequence[str], since: datetime
) -> dict[str, int]:
    """Open posts first seen (or posted) since `since`, by domain."""
    if not domains:
        return {}
    seen_from = func.coalesce(JobPosting.posted_at, JobPosting.first_seen_at)
    rows = await db.execute(
        select(DomainJobBoard.domain, func.count())
        .join(JobPosting, JobPosting.board_id == DomainJobBoard.board_id)
        .where(
            DomainJobBoard.domain.in_(domains),
            JobPosting.status == "open",
            seen_from >= since,
        )
        .group_by(DomainJobBoard.domain)
    )
    return {domain: count for domain, count in rows.all()}


async def has_job_index(db: AsyncSession) -> bool:
    """Whether any board was ever linked: without one, a zero is "not known"."""
    return bool(await db.scalar(select(exists().where(DomainJobBoard.domain.is_not(None)))))


async def has_funding_index(db: AsyncSession) -> bool:
    return bool(await db.scalar(select(exists().where(FundingRound.id.is_not(None)))))
