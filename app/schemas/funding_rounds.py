from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel


class FundingRoundSourceItem(BaseModel):
    """A report of the round: a funding signal, or (provider
    `investor_portfolio`, no signal) the company appearing on an investor's
    portfolio page."""

    signal_id: UUID | None
    provider: str
    url: str
    title: str


class OpenRole(BaseModel):
    """An open posting on the company's own board, in the shape company
    discovery returns postings."""

    title: str
    url: str
    locations: list[str]
    country: str | None
    workplace_type: str | None
    employment_type: str | None
    posted_at: datetime | None


class FundingRoundItem(BaseModel):
    round_id: UUID
    domain: str
    company_name: str | None
    stage: str | None
    amount_usd: int | None
    announced_on: date
    # event_date: a report dates the round; publication: when it was
    # reported; observed: when it was first read.
    date_basis: str
    sources: list[FundingRoundSourceItem]
    open_roles: list[OpenRole]
    # Investors whose portfolio page lists the company now.
    backed_by: list[str] = []


class FundingRoundsResponse(BaseModel):
    items: list[FundingRoundItem]
    # Pass back as `cursor` for older rounds; null on the last page.
    next_cursor: str | None
