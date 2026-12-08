"""Read side of ATS job ingestion: the boards a domain's own site linked
to, and their postings. Writes stay in app/db/job_ingest.py. Postings are
shared public data (no caller column): any authorized reader of a domain's
research sees the same jobs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, not_, or_, select, true
from sqlalchemy.dialects.postgresql import array as pg_array
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting
from app.models.portfolio import PortfolioEntry
from app.models.uk_sponsor import UkLicensedSponsor

# A company with more listed roles than this is summarized by its counts.
MAX_POSTINGS = 200


@dataclass(frozen=True)
class BoardRow:
    id: UUID
    provider: str
    region: str
    board_token: str
    last_checked_at: datetime | None
    last_complete_scan_at: datetime | None
    discovered_from_url: str | None


@dataclass(frozen=True)
class PostingRow:
    board_id: UUID
    external_id: str
    title: str
    source_url: str
    locations: list[str]
    workplace_type: str | None
    department: str | None
    employment_type: str | None
    posted_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    country: str | None
    description_text: str | None


async def boards_for_domain(db: AsyncSession, *, domain: str) -> list[BoardRow]:
    rows = await db.execute(
        select(JobBoard, DomainJobBoard.discovered_from_url)
        .join(DomainJobBoard, DomainJobBoard.board_id == JobBoard.id)
        .where(DomainJobBoard.domain == domain)
        .order_by(JobBoard.provider, JobBoard.board_token)
    )
    return [
        BoardRow(
            id=board.id,
            provider=board.provider,
            region=board.region,
            board_token=board.board_token,
            last_checked_at=board.last_checked_at,
            last_complete_scan_at=board.last_complete_scan_at,
            discovered_from_url=discovered_from_url,
        )
        for board, discovered_from_url in rows.all()
    ]


async def open_postings(
    db: AsyncSession, *, board_ids: list[UUID], limit: int = MAX_POSTINGS
) -> list[PostingRow]:
    """Open postings only: a closed one is history, not an opening. Newest
    sighting first."""
    if not board_ids:
        return []
    rows = await db.execute(
        select(
            JobPosting.board_id,
            JobPosting.external_id,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.locations,
            JobPosting.workplace_type,
            JobPosting.department,
            JobPosting.employment_type,
            JobPosting.posted_at,
            JobPosting.first_seen_at,
            JobPosting.last_seen_at,
            JobPosting.country,
            JobPosting.description_text,
        )
        .where(JobPosting.board_id.in_(board_ids), JobPosting.status == "open")
        .order_by(JobPosting.last_seen_at.desc(), JobPosting.title, JobPosting.external_id)
        .limit(limit)
    )
    return [PostingRow(**row._asdict()) for row in rows.all()]


async def posting_counts(db: AsyncSession, *, board_ids: list[UUID]) -> dict[str, int]:
    if not board_ids:
        return {}
    rows = await db.execute(
        select(JobPosting.status, func.count())
        .where(JobPosting.board_id.in_(board_ids))
        .group_by(JobPosting.status)
    )
    return {status: count for status, count in rows.all()}


async def domain_for_board(db: AsyncSession, *, provider: str, board_token: str) -> str | None:
    """The domain whose own site links to this board, when exactly one does.
    Two domains linking the same board is ambiguous: no answer."""
    rows = await db.execute(
        select(DomainJobBoard.domain)
        .join(JobBoard, JobBoard.id == DomainJobBoard.board_id)
        .where(JobBoard.provider == provider, JobBoard.board_token_key == board_token)
        .limit(2)
    )
    domains = list(rows.scalars())
    return domains[0] if len(domains) == 1 else None


@dataclass(frozen=True)
class IndexPostingRow:
    domain: str
    provider: str
    region: str
    board_token: str
    external_id: str
    title: str
    source_url: str
    locations: list[str]
    country: str | None
    workplace_type: str | None
    employment_type: str | None
    posted_at: datetime | None
    description_text: str | None
    content_hash: str


async def index_postings(
    db: AsyncSession,
    *,
    title_terms: list[list[str]],
    seen_since: datetime,
    prefer_remote: bool,
    prefer_location: str | None,
    prefer_country: str | None,
    limit: int,
    uk_sponsors_first: bool = False,
    places: PlaceFilter | None = None,
) -> list[IndexPostingRow]:
    """Open postings seen since `seen_since` whose title contains every term
    of at least one role, on boards tied to exactly one domain. With
    `uk_sponsors_first`, companies on the UK sponsor register lead; then
    those in the requested country, remote ones when the request is remote,
    those naming the location, and the most recently seen. With `places`,
    only postings the person could take: in a country or naming a place
    they gave, or remote and not tied to another country."""
    role_matches = [
        and_(*(JobPosting.title.ilike(f"%{_like(term)}%") for term in terms))
        for terms in title_terms
        if terms
    ]
    if not role_matches:
        return []
    single_owner = (
        select(DomainJobBoard.board_id)
        .group_by(DomainJobBoard.board_id)
        .having(func.count() == 1)
        .scalar_subquery()
    )
    location_text = func.array_to_string(JobPosting.locations, " ")
    # The domain's first label as a register name key ("monzo.com" -> monzo).
    domain_key = func.regexp_replace(
        func.lower(func.split_part(DomainJobBoard.domain, ".", 1)), "[^a-z0-9]", "", "g"
    )
    on_register = (
        select(UkLicensedSponsor.id)
        .where(UkLicensedSponsor.name_keys.contains(pg_array([domain_key])))
        .exists()
    )
    # Investor-backed companies (their own portfolio pages) are offered first
    # among equally placed postings: funded, so likely to answer. Which
    # postings are considered, never how a match scores.
    backed = (
        select(PortfolioEntry.id)
        .where(
            or_(
                PortfolioEntry.domain == DomainJobBoard.domain,
                PortfolioEntry.site_domain == DomainJobBoard.domain,
            ),
            PortfolioEntry.gone_at.is_(None),
        )
        .exists()
    )
    rank = [
        case((on_register, 0), else_=1) if uk_sponsors_first else None,
        case((JobPosting.country == prefer_country, 0), else_=1) if prefer_country else None,
        case((backed, 0), else_=1),
        case((JobPosting.workplace_type == "remote", 0), else_=1) if prefer_remote else None,
        case((location_text.ilike(f"%{_like(prefer_location)}%"), 0), else_=1)
        if prefer_location
        else None,
    ]
    rows = await db.execute(
        select(
            DomainJobBoard.domain,
            JobBoard.provider,
            JobBoard.region,
            JobBoard.board_token,
            JobPosting.external_id,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.locations,
            JobPosting.country,
            JobPosting.workplace_type,
            JobPosting.employment_type,
            JobPosting.posted_at,
            JobPosting.description_text,
            JobPosting.content_hash,
        )
        .join(JobBoard, JobBoard.id == JobPosting.board_id)
        .join(DomainJobBoard, DomainJobBoard.board_id == JobPosting.board_id)
        .where(
            JobPosting.status == "open",
            JobPosting.last_seen_at >= seen_since,
            JobPosting.board_id.in_(single_owner),
            or_(*role_matches),
            *([_in_places(places, location_text)] if places else []),
        )
        .order_by(*(r for r in rank if r is not None), JobPosting.last_seen_at.desc())
        .limit(limit)
    )
    return [IndexPostingRow(**row._asdict()) for row in rows.all()]


@dataclass(frozen=True)
class PostingSearch:
    roles: list[list[str]]  # title words; a title must hold every word of one role
    keywords: list[str]  # any one in the title or the description
    city: str | None
    countries: list[str]
    remote: bool | None
    posted_since: datetime
    seen_since: datetime
    limit: int


async def search_postings(db: AsyncSession, search: PostingSearch) -> list[IndexPostingRow]:
    """Open, recently posted postings on single-owner boards, newest first."""
    location_text = func.array_to_string(JobPosting.locations, " ")
    single_owner = (
        select(DomainJobBoard.board_id)
        .group_by(DomainJobBoard.board_id)
        .having(func.count() == 1)
        .scalar_subquery()
    )
    posted = func.coalesce(JobPosting.posted_at, JobPosting.first_seen_at)
    rules: list[Any] = [
        JobPosting.status == "open",
        JobPosting.last_seen_at >= search.seen_since,
        JobPosting.board_id.in_(single_owner),
        posted >= search.posted_since,
    ]
    role_matches = [
        and_(*(JobPosting.title.ilike(f"%{_like(w)}%") for w in words))
        for words in search.roles
        if words
    ]
    if role_matches:
        rules.append(or_(*role_matches))
    if search.keywords:
        rules.append(
            or_(
                *(
                    or_(
                        JobPosting.title.ilike(f"%{_like(k)}%"),
                        JobPosting.description_text.ilike(f"%{_like(k)}%"),
                    )
                    for k in search.keywords
                )
            )
        )
    if search.city:
        rules.append(location_text.ilike(f"%{_like(search.city)}%"))
    if search.countries:
        rules.append(JobPosting.country.in_(search.countries))
    if search.remote:
        rules.append(or_(JobPosting.workplace_type == "remote", location_text.ilike("%remote%")))
    rows = await db.execute(
        select(
            DomainJobBoard.domain,
            JobBoard.provider,
            JobBoard.region,
            JobBoard.board_token,
            JobPosting.external_id,
            JobPosting.title,
            JobPosting.source_url,
            JobPosting.locations,
            JobPosting.country,
            JobPosting.workplace_type,
            JobPosting.employment_type,
            JobPosting.posted_at,
            JobPosting.description_text,
            JobPosting.content_hash,
        )
        .join(JobBoard, JobBoard.id == JobPosting.board_id)
        .join(DomainJobBoard, DomainJobBoard.board_id == JobPosting.board_id)
        .where(*rules)
        .order_by(posted.desc())
        .limit(search.limit)
    )
    return [IndexPostingRow(**row._asdict()) for row in rows.all()]


@dataclass(frozen=True)
class PlaceFilter:
    countries: frozenset[str]  # ISO codes the person can work in onsite
    names: tuple[str, ...]  # place names a posting's locations may name
    remote: bool
    home: str | None  # a remote posting tied to a country must be tied to this one


def _in_places(places: PlaceFilter, location_text: Any) -> Any:
    options: list[Any] = []
    if places.countries:
        options.append(JobPosting.country.in_(sorted(places.countries)))
    options += [location_text.ilike(f"%{_like(name)}%") for name in places.names if name]
    if places.remote:
        remote = or_(JobPosting.workplace_type == "remote", location_text.ilike("%remote%"))
        if places.home is None:
            options.append(remote)
        else:
            tied_elsewhere = and_(
                JobPosting.country.is_not(None), JobPosting.country != places.home
            )
            options.append(and_(remote, not_(tied_elsewhere)))
    return or_(*options) if options else true()


def _like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class IndexBoardRow:
    domain: str
    provider: str
    region: str
    board_token: str


async def stale_index_boards(
    db: AsyncSession, *, checked_before: datetime, limit: int
) -> list[IndexBoardRow]:
    """Boards tied to exactly one domain, never fully scanned or not since
    `checked_before`; the longest unchecked first."""
    single_owner = (
        select(DomainJobBoard.board_id)
        .group_by(DomainJobBoard.board_id)
        .having(func.count() == 1)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(DomainJobBoard.domain, JobBoard.provider, JobBoard.region, JobBoard.board_token)
        .join(JobBoard, JobBoard.id == DomainJobBoard.board_id)
        .where(
            JobBoard.id.in_(single_owner),
            or_(JobBoard.last_checked_at.is_(None), JobBoard.last_checked_at < checked_before),
        )
        .order_by(JobBoard.last_checked_at.asc().nulls_first(), JobBoard.board_token)
        .limit(limit)
    )
    return [IndexBoardRow(**row._asdict()) for row in rows.all()]


async def described_external_ids(
    db: AsyncSession, *, provider: str, region: str, board_token_key: str
) -> frozenset[str]:
    """External ids on one board whose description is stored, so a scan
    does not read their detail again. Empty for an unknown board."""
    rows = await db.execute(
        select(JobPosting.external_id)
        .join(JobBoard, JobBoard.id == JobPosting.board_id)
        .where(
            JobBoard.provider == provider,
            JobBoard.region == region,
            JobBoard.board_token_key == board_token_key,
            JobPosting.description_text.is_not(None),
        )
    )
    return frozenset(rows.scalars())
