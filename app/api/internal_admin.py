from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.admin_headers import AdminAttribution, require_admin_attribution
from app.core.database import get_db
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.internal_admin import (
    AdminActionAccepted,
    AdminCompanySummary,
    AdminResearchRunDetail,
    AdminRunPage,
    AdminSourceActionIn,
    AdminSourceItem,
    AdminSourcePage,
    AdminStats,
)
from app.services import internal_admin, internal_admin_research

router = APIRouter(prefix="/internal/admin", tags=["internal-admin"])
_read = require_service_caller(ServiceScope.ADMIN_READ, lambda: settings.admin_read_callers)
_write = require_service_caller(ServiceScope.ADMIN_WRITE, lambda: settings.admin_write_callers)


@router.get("/stats", response_model=AdminStats)
async def stats(
    range: str = Query("30d", pattern="^(7d|30d|90d)$"),
    _: object = Depends(_read),
    db: AsyncSession = Depends(get_db),
) -> AdminStats:
    days = int(range.removesuffix("d"))
    end_at = datetime.now(UTC)
    return await internal_admin.stats(db, start_at=end_at - timedelta(days=days), end_at=end_at)


@router.get("/failures", response_model=AdminRunPage)
async def failures(
    cursor: str | None = Query(None, max_length=512),
    limit: int = Query(25, ge=1, le=100),
    _: object = Depends(_read),
    db: AsyncSession = Depends(get_db),
) -> AdminRunPage:
    items, next_cursor = await internal_admin.list_failures(db, cursor=cursor, limit=limit)
    return AdminRunPage(items=items, next_cursor=next_cursor)


@router.get("/sources", response_model=AdminSourcePage)
async def sources(
    provider: str | None = None,
    failing: bool = False,
    cursor: str | None = Query(None, max_length=512),
    limit: int = Query(25, ge=1, le=100),
    _: object = Depends(_read),
    db: AsyncSession = Depends(get_db),
) -> AdminSourcePage:
    return await internal_admin.sources(
        db, provider=provider, failing=failing, cursor=cursor, limit=limit
    )


@router.get("/companies/{domain}", response_model=AdminCompanySummary)
async def company(
    domain: str, _: object = Depends(_read), db: AsyncSession = Depends(get_db)
) -> AdminCompanySummary:
    return await internal_admin.company(db, domain=domain)


@router.get("/research-runs/{run_id}", response_model=AdminResearchRunDetail)
async def research_run(
    run_id: UUID, _: object = Depends(_read), db: AsyncSession = Depends(get_db)
) -> AdminResearchRunDetail:
    return await internal_admin_research.research_run_detail(db, run_id=run_id)


@router.post("/sources/{source_id}/pause", response_model=AdminSourceItem)
async def pause_source(
    source_id: UUID,
    body: AdminSourceActionIn,
    attribution: AdminAttribution = Depends(require_admin_attribution),
    _: ServiceCaller = Depends(_write),
    db: AsyncSession = Depends(get_db),
) -> AdminSourceItem:
    source = await internal_admin.set_source_paused(
        db,
        source_id=source_id,
        paused=True,
        confirm=body.confirm,
        actor=attribution.actor_id,
        reason=attribution.reason,
    )
    return source


@router.post("/sources/{source_id}/resume", response_model=AdminSourceItem)
async def resume_source(
    source_id: UUID,
    attribution: AdminAttribution = Depends(require_admin_attribution),
    _: ServiceCaller = Depends(_write),
    db: AsyncSession = Depends(get_db),
) -> AdminSourceItem:
    return await internal_admin.set_source_paused(
        db, source_id=source_id, paused=False, actor=attribution.actor_id, reason=attribution.reason
    )


@router.post(
    "/sources/{source_id}/scan",
    response_model=AdminActionAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def scan_source(
    source_id: UUID,
    attribution: AdminAttribution = Depends(require_admin_attribution),
    caller: ServiceCaller = Depends(_write),
    db: AsyncSession = Depends(get_db),
) -> AdminActionAccepted:
    request_id = await internal_admin.scan_source(
        db,
        source_id=source_id,
        caller=caller,
        actor=attribution.actor_id,
        reason=attribution.reason,
    )
    return AdminActionAccepted(status="queued", request_id=request_id)
