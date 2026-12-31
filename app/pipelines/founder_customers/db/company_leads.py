"""Reads for customer search's own-data sources: open job posts, Hacker
News hiring posts and YC/BetaList entries that mention a search term, and the
funding and portfolio facts that raise a company's score. Read only.

Terms are matched with Postgres full-text search: every word of the term in
the text, in any order (plainto_tsquery), or the exact words in order for a
company name (phraseto_tsquery). Open job posts use job_postings_search_idx
(migration d4b8e2f6a1c9); the other sources are small."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import Text, cast, func, literal, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.funding_rounds import has_active_source, sources_for
from app.domain.signal_lifecycle import SignalLifecycleStatus
from app.models.company_signal import CompanySignal
from app.models.domain_job_board import DomainJobBoard
from app.models.funding_round import FundingRound
from app.models.job_posting import SEARCH_DOCUMENT, SEARCH_WHERE, JobPosting
from app.models.portfolio import PortfolioEntry
from app.models.register_discovery import RegisterDiscovery
from app.models.signal_evidence import SignalEvidence
from app.models.signal_source_item import SignalSourceItem
from app.models.signal_source_revision import SignalSourceRevision
from app.pipelines.founder_customers.schemas.customer_search import FoundFunding

HN_HIRING = "hn_hiring"
HIRING_ANNOUNCEMENT = "hiring_announcement"
REGISTER_SOURCES = ("yc", "betalist")
# ts_headline: one passage around the matched words, exactly as the post has
# it (no added markers), so it can be shown as a quote.
_HEADLINE = 'MaxFragments=1, MaxWords=35, MinWords=15, StartSel="", StopSel=""'


@dataclass(frozen=True)
class PostRow:
    domain: str
    title: str
    url: str
    posted_at: datetime | None
    quote: str


@dataclass(frozen=True)
class HnRow:
    domain: str
    excerpt: str
    url: str | None
    event_date: date | None


@dataclass(frozen=True)
class RegisterRow:
    source: str
    external_id: str
    name: str
    domain: str
    one_liner: str | None
    betalist_url: str | None


def _query(term: str, *, exact: bool):
    fn = func.phraseto_tsquery if exact else func.plainto_tsquery
    return fn("english", term)


async def job_posts(
    db: AsyncSession, *, term: str, exact: bool, countries: list[str], limit: int
) -> list[PostRow]:
    """Open posts whose title or text has the term, newest first. With
    countries, only posts in them or remote ones."""
    query_ = _query(term, exact=exact)
    statement = (
        select(
            DomainJobBoard.domain,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.posted_at,
            func.ts_headline(
                "english",
                func.coalesce(JobPosting.description_text, JobPosting.title),
                query_,
                _HEADLINE,
            ),
        )
        .join(DomainJobBoard, DomainJobBoard.board_id == JobPosting.board_id)
        .where(
            # Written exactly as the index is, so Postgres uses it.
            literal_column(SEARCH_WHERE),
            literal_column(SEARCH_DOCUMENT).op("@@")(query_),
        )
        .order_by(JobPosting.posted_at.desc().nulls_last())
        .limit(limit)
    )
    if countries:
        statement = statement.where(
            or_(JobPosting.country.in_(countries), JobPosting.workplace_type == "remote")
        )
    return [
        PostRow(domain=d, title=t, url=u, posted_at=p, quote=q)
        for d, t, u, p, q in await db.execute(statement)
    ]


async def hn_posts(
    db: AsyncSession, *, term: str, exact: bool, since: date, limit: int
) -> list[HnRow]:
    """Active HN hiring claims whose stored excerpt has the term."""
    query_ = _query(term, exact=exact)
    statement = (
        select(
            CompanySignal.domain,
            SignalEvidence.excerpt,
            func.coalesce(SignalSourceRevision.observed_url, SignalSourceItem.normalized_url),
            CompanySignal.event_date,
        )
        .join(SignalSourceItem, SignalSourceItem.id == CompanySignal.source_item_id)
        .join(SignalEvidence, SignalEvidence.signal_id == CompanySignal.id)
        .outerjoin(
            SignalSourceRevision, SignalSourceRevision.id == CompanySignal.current_revision_id
        )
        .where(
            SignalSourceItem.provider == HN_HIRING,
            CompanySignal.signal_type == HIRING_ANNOUNCEMENT,
            CompanySignal.lifecycle_status == SignalLifecycleStatus.ACTIVE.value,
            SignalEvidence.excerpt_purged_at.is_(None),
            CompanySignal.event_date >= since,
            func.to_tsvector("english", SignalEvidence.excerpt).op("@@")(query_),
        )
        .order_by(CompanySignal.event_date.desc())
        .limit(limit)
    )
    return [
        HnRow(domain=d, excerpt=e, url=u, event_date=when)
        for d, e, u, when in await db.execute(statement)
        if e
    ]


def _register_text():
    data = RegisterDiscovery.raw_data
    return (
        func.coalesce(data["one_liner"].astext, "")
        + literal(" ")
        + func.coalesce(data["long_description"].astext, "")
        + literal(" ")
        + func.coalesce(data["tagline"].astext, "")
        + literal(" ")
        + func.coalesce(cast(data["industries"], Text), "")
        + literal(" ")
        + func.coalesce(cast(data["tags"], Text), "")
    )


async def register_entries(
    db: AsyncSession, *, term: str, exact: bool, limit: int
) -> list[RegisterRow]:
    """YC and BetaList companies (with a website) whose description has the term."""
    data = RegisterDiscovery.raw_data
    statement = (
        select(
            RegisterDiscovery.source,
            RegisterDiscovery.external_id,
            RegisterDiscovery.company_name,
            RegisterDiscovery.domain,
            func.coalesce(data["one_liner"].astext, data["tagline"].astext),
            data["betalist_url"].astext,
        )
        .where(
            RegisterDiscovery.source.in_(REGISTER_SOURCES),
            RegisterDiscovery.domain.is_not(None),
            func.to_tsvector("english", _register_text()).op("@@")(_query(term, exact=exact)),
        )
        .order_by(RegisterDiscovery.discovered_at.desc())
        .limit(limit)
    )
    return [
        RegisterRow(source=s, external_id=e, name=n, domain=d, one_liner=o, betalist_url=b)
        for s, e, n, d, o, b in await db.execute(statement)
    ]


async def described_as(db: AsyncSession, *, domains: list[str], words: list[str]) -> set[str]:
    """Of `domains`, those whose YC or BetaList description has any of the
    company words: only raises a score, never adds a company."""
    if not domains or not words:
        return set()
    matches = [
        func.to_tsvector("english", _register_text()).op("@@")(_query(w, exact=False))
        for w in words
    ]
    statement = select(RegisterDiscovery.domain).where(
        RegisterDiscovery.source.in_(REGISTER_SOURCES),
        RegisterDiscovery.domain.in_(domains),
        or_(*matches),
    )
    return {d for (d,) in await db.execute(statement) if d}


async def latest_rounds(db: AsyncSession, *, domains: list[str]) -> dict[str, FoundFunding]:
    """The newest funding round of each of `domains` that an active report
    still backs (the funding index's own rule), with that report's page."""
    if not domains:
        return {}
    statement = (
        select(
            FundingRound.id,
            FundingRound.domain,
            FundingRound.stage,
            FundingRound.amount_usd,
            FundingRound.announced_on,
        )
        .where(FundingRound.domain.in_(domains), has_active_source())
        .distinct(FundingRound.domain)
        .order_by(FundingRound.domain, FundingRound.announced_on.desc(), FundingRound.id.desc())
    )
    rows = (await db.execute(statement)).all()
    pages: dict[UUID, str] = {}
    for source in await sources_for(db, round_ids=[row.id for row in rows]):
        if source.url:
            pages.setdefault(source.round_id, source.url)
    return {
        row.domain: FoundFunding(
            stage=row.stage,
            amount_usd=row.amount_usd,
            reported_on=row.announced_on,
            url=pages.get(row.id),
        )
        for row in rows
    }


async def tags(db: AsyncSession, *, domains: list[str]) -> dict[str, list[str]]:
    """What YC or BetaList files each of `domains` under, in their words."""
    if not domains:
        return {}
    data = RegisterDiscovery.raw_data
    statement = (
        select(RegisterDiscovery.domain, data["tags"])
        .where(
            RegisterDiscovery.source.in_(REGISTER_SOURCES),
            RegisterDiscovery.domain.in_(domains),
        )
        .order_by(RegisterDiscovery.discovered_at.desc())
    )
    found: dict[str, list[str]] = {}
    for domain, listed in await db.execute(statement):
        words = [t.strip() for t in listed or [] if isinstance(t, str) and t.strip()]
        if domain and words:
            found.setdefault(domain, list(dict.fromkeys(words)))
    return found


async def in_portfolios(db: AsyncSession, *, domains: list[str]) -> set[str]:
    """Of `domains`, those still listed on an investor's portfolio page."""
    if not domains:
        return set()
    statement = select(PortfolioEntry.domain).where(
        PortfolioEntry.domain.in_(domains), PortfolioEntry.gone_at.is_(None)
    )
    return {d for (d,) in await db.execute(statement)}
