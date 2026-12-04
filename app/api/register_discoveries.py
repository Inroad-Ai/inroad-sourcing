"""HTTP layer for /v1/register-discoveries: which companies a public
register named, for readers that match them against their own data.
Signals read scope. No business logic here; see services/register_feed.py."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.register_discovery_feed import RegisterDiscoveryFeedResponse
from app.services import register_feed

MAX_FEED_LIMIT = 5000
MAX_FEED_DAYS = 365

router = APIRouter(prefix="/v1/register-discoveries", tags=["register-discoveries"])

_read_caller = require_service_caller(
    ServiceScope.SIGNALS_READ, lambda: settings.signal_read_callers
)


@router.get("/feed", response_model=RegisterDiscoveryFeedResponse)
async def register_discovery_feed(
    source: str = Query(..., pattern=r"^[a-z0-9_]{1,40}$"),
    days: int = Query(90, ge=1, le=MAX_FEED_DAYS),
    limit: int = Query(500, ge=1, le=MAX_FEED_LIMIT),
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> RegisterDiscoveryFeedResponse:
    return await register_feed.feed(db, source=source, days=days, limit=limit)
