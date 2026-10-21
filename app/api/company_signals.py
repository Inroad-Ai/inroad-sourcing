"""HTTP layer for /v1/company-signals. Trusted-network only, like every
route here - see CLAUDE.md's Security boundary. No business logic or
direct DB access; that lives in services/signal_api.py."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.company_signals import SignalListResponse, SignalRunRequest, SignalRunResult
from app.services import signal_api
from app.services.signal_api import MAX_PAGE_SIZE

router = APIRouter(prefix="/v1/company-signals", tags=["company-signals"])


@router.post("", response_model=SignalRunResult, status_code=202)
async def request_signal_collection(
    body: SignalRunRequest, db: AsyncSession = Depends(get_db)
) -> SignalRunResult:
    """Request a signal collection run. 503 while collection is disabled.
    The same request_id returns the existing run."""
    return await signal_api.start_signal_run(db, domain=body.domain, request_id=body.request_id)


@router.get("/runs/{run_id}", response_model=SignalRunResult)
async def get_signal_run(run_id: UUID, db: AsyncSession = Depends(get_db)) -> SignalRunResult:
    return await signal_api.get_signal_run(db, run_id=run_id)


@router.get("", response_model=SignalListResponse)
async def list_company_signals(
    domain: str = Query(..., min_length=1, max_length=253),
    limit: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(None, max_length=512),
    include_invalidated: bool = Query(False),
    current_only: bool = Query(False),
    db: AsyncSession = Depends(get_db),
) -> SignalListResponse:
    """A company's persisted signals with freshness computed now. Active
    signals only unless include_invalidated=true (history is kept, never
    deleted)."""
    return await signal_api.list_company_signals(
        db,
        domain=domain,
        limit=limit,
        cursor=cursor,
        include_invalidated=include_invalidated,
        current_only=current_only,
    )
