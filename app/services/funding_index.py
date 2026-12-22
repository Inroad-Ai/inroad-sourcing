"""The funding index (inroad-docs proposals/hiring-intent-2026-11-07.md,
section 5a): funding signals, from any provider, read into one row per
round; and the rounds read back with each company's open roles.

Building is incremental and safe to repeat: signals are read after a stored
position, oldest first, and a signal already in a round keeps it. A signal
invalidated later takes its round off the read side (a round needs an
active report), so nothing is ever deleted here."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_factory
from app.core.errors import AppError
from app.db import funding_rounds as rounds_db
from app.db import portfolio as portfolio_db
from app.domain.funding import DateBasis, read_round
from app.domain.investors import BY_SLUG
from app.schemas.funding_rounds import (
    FundingRoundItem,
    FundingRoundSourceItem,
    FundingRoundsResponse,
    OpenRole,
)

PROGRESS = "funding-signals"
BATCH = 200
MAX_BATCHES_PER_RUN = 50
MAX_PAGE_SIZE = 100
ROLES_PER_COMPANY = 20
DEFAULT_LOOKBACK = timedelta(days=365)


@dataclass
class RefreshReport:
    read: int = 0
    rounds_touched: int = 0


async def refresh(
    sessions: Callable[[], AsyncSession] = async_session_factory,
) -> RefreshReport:
    report = RefreshReport()
    touched: set[UUID] = set()
    for _ in range(MAX_BATCHES_PER_RUN):
        async with sessions() as db:
            after = await rounds_db.progress(db, name=PROGRESS)
            signals = await rounds_db.funding_signals_after(db, after=after, limit=BATCH)
            for signal in signals:
                announced_on, basis = _dated(signal)
                touched.add(
                    await rounds_db.record(
                        db,
                        signal_id=signal.id,
                        domain=signal.domain,
                        company_name=signal.matched_alias,
                        facts=read_round(
                            " ".join(filter(None, (signal.title, signal.description)))
                        ),
                        announced_on=announced_on,
                        basis=basis,
                    )
                )
            if signals:
                last = signals[-1]
                await rounds_db.save_progress(
                    db, name=PROGRESS, position=(last.created_at, last.id)
                )
            await db.commit()
        report.read += len(signals)
        if len(signals) < BATCH:
            break
    report.rounds_touched = len(touched)
    return report


def _dated(signal: rounds_db.FundingSignalRow) -> tuple[date, DateBasis]:
    if signal.event_date is not None:
        return signal.event_date, DateBasis.EVENT_DATE
    if signal.published_at is not None:
        return signal.published_at.astimezone(UTC).date(), DateBasis.PUBLICATION
    return signal.first_observed_at.astimezone(UTC).date(), DateBasis.OBSERVED


async def list_rounds(
    db: AsyncSession,
    *,
    since: date | None,
    limit: int,
    cursor: str | None,
    domains: list[str] | None = None,
) -> FundingRoundsResponse:
    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise AppError("invalid_limit", f"limit must be 1..{MAX_PAGE_SIZE}", status_code=422)
    start = since or (datetime.now(UTC).date() - DEFAULT_LOOKBACK)
    rows = await rounds_db.list_rounds(
        db,
        since=start,
        after=_decode(cursor) if cursor else None,
        limit=limit,
        domains=domains,
    )
    sources = await rounds_db.sources_for(db, round_ids=[row.id for row in rows])
    backers = await portfolio_db.backers(db, domains=sorted({row.domain for row in rows}))
    roles = await rounds_db.open_roles(
        db, domains=sorted({row.domain for row in rows}), per_domain=ROLES_PER_COMPANY
    )
    by_round: dict[UUID, list[FundingRoundSourceItem]] = {}
    for source in sources:
        by_round.setdefault(source.round_id, []).append(
            FundingRoundSourceItem(
                signal_id=source.signal_id,
                provider=source.provider,
                url=source.url,
                title=source.title,
            )
        )
    by_domain: dict[str, list[OpenRole]] = {}
    for role in roles:
        by_domain.setdefault(role.domain, []).append(
            OpenRole(
                title=role.title,
                url=role.source_url,
                locations=list(role.locations or []),
                country=role.country,
                workplace_type=role.workplace_type,
                employment_type=role.employment_type,
                posted_at=role.posted_at,
            )
        )
    items = [
        FundingRoundItem(
            round_id=row.id,
            domain=row.domain,
            company_name=row.company_name,
            stage=row.stage,
            amount_usd=row.amount_usd,
            announced_on=row.announced_on,
            date_basis=row.date_basis,
            sources=by_round.get(row.id, []),
            open_roles=by_domain.get(row.domain, []),
            backed_by=[BY_SLUG[s].name for s in backers.get(row.domain, []) if s in BY_SLUG],
        )
        for row in rows
    ]
    next_cursor = _encode(rows[-1].announced_on, rows[-1].id) if len(rows) == limit else None
    return FundingRoundsResponse(items=items, next_cursor=next_cursor)


def _encode(on: date, round_id: UUID) -> str:
    return base64.urlsafe_b64encode(f"{on.isoformat()}|{round_id}".encode()).decode().rstrip("=")


def _decode(cursor: str) -> tuple[date, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        on, round_id = raw.split("|")
        return date.fromisoformat(on), UUID(round_id)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise AppError(
            "invalid_cursor", "Not a cursor this service issued", status_code=422
        ) from None
