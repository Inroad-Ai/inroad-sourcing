"""HTTP layer for /v1/funding-rounds: the funding index, read by inroad-api
with the signals read scope (public company facts, like the signal feed)."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.funding_rounds import FundingRoundsResponse
from app.services import funding_index
from app.services.funding_index import MAX_PAGE_SIZE

router = APIRouter(prefix="/v1/funding-rounds", tags=["funding-rounds"])

_read_caller = require_service_caller(
    ServiceScope.SIGNALS_READ, lambda: settings.signal_read_callers
)


@router.get("", response_model=FundingRoundsResponse)
async def list_funding_rounds(
    since: date | None = Query(
        None, description="Rounds announced on or after; default a year ago."
    ),
    limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(None, max_length=512),
    domain: list[str] | None = Query(None, max_length=100, description="Only these companies."),
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> FundingRoundsResponse:
    """Funding rounds, newest first, each with the reports it rests on and
    the company's open roles."""
    return await funding_index.list_rounds(
        db, since=since, limit=limit, cursor=cursor, domains=[d.lower() for d in domain or []]
    )
