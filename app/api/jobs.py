"""HTTP layer for /v1/jobs: the open ATS postings a consumer matches
against its own data. Signals read scope, as the other feeds a second
service reads. No business logic here; see services/job_feed.py."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.job_feed import JobFeedResponse
from app.services import job_feed

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])

_read_caller = require_service_caller(
    ServiceScope.SIGNALS_READ, lambda: settings.signal_read_callers
)


@router.get("/feed", response_model=JobFeedResponse)
async def jobs_feed(
    limit: int = Query(50, ge=1, le=job_feed.MAX_FEED_PAGE_SIZE),
    cursor: str | None = Query(None, max_length=512),
    since: datetime | None = Query(None),
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> JobFeedResponse:
    """Open postings across every company, oldest seen first, after
    `cursor` or from `since` on. Public posting fields, including the
    posting's own text where the board published one."""
    return await job_feed.feed(db, limit=limit, cursor=cursor, since=since)
