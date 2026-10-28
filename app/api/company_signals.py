"""HTTP layer for /v1/company-signals. Every route resolves, in this order,
and stops at the first refusal: A-03 service authentication for its scope
(503 with no keys configured), then the per-caller quota, then the request
itself. A run's owner is the authenticated caller, never a value from the
request. No business logic or DB access here; that lives in
services/signal_api.py."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.caller_quota import CallerQuota
from app.core.database import get_db
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.company_signals import (
    SignalFeedResponse,
    SignalListResponse,
    SignalRunRequest,
    SignalRunResult,
)
from app.services import signal_api
from app.services.signal_api import MAX_FEED_PAGE_SIZE, MAX_PAGE_SIZE, SignalQuotaBucket

router = APIRouter(prefix="/v1/company-signals", tags=["company-signals"])

_collect_caller = require_service_caller(
    ServiceScope.SIGNALS_COLLECT, lambda: settings.signal_collect_callers
)
_read_caller = require_service_caller(
    ServiceScope.SIGNALS_READ, lambda: settings.signal_read_callers
)


def get_caller_quota() -> CallerQuota | None:
    try:
        return CallerQuota(get_redis_pool(), key_prefix="sourcing:signals:quota")
    except RuntimeError:  # pool not started: no quota backend, so refuse
        return None


async def collect_access(
    caller: ServiceCaller = Depends(_collect_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    await signal_api.enforce_quota(quota, SignalQuotaBucket.RUN_CREATE, caller)
    return caller


async def status_access(
    caller: ServiceCaller = Depends(_collect_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    await signal_api.enforce_quota(quota, SignalQuotaBucket.RUN_STATUS, caller)
    return caller


async def read_access(
    caller: ServiceCaller = Depends(_read_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    await signal_api.enforce_quota(quota, SignalQuotaBucket.READ, caller)
    return caller


@router.post(
    "",
    response_model=SignalRunResult,
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": SignalRunRequest.model_json_schema()}},
        }
    },
)
async def request_signal_collection(
    request: Request,
    caller: ServiceCaller = Depends(collect_access),
    db: AsyncSession = Depends(get_db),
) -> SignalRunResult:
    """Request a signal collection run. 503 while collection is disabled.
    The same request_id from the same caller returns the existing run. The
    body is read after authentication, so an unauthenticated request gets
    the auth refusal rather than a 422."""
    try:
        body = SignalRunRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False, include_input=False)) from None
    return await signal_api.start_signal_run(
        db, caller=caller, domain=body.domain, request_id=body.request_id
    )


@router.get("/runs/{run_id}", response_model=SignalRunResult)
async def get_signal_run(
    run_id: UUID,
    caller: ServiceCaller = Depends(status_access),
    db: AsyncSession = Depends(get_db),
) -> SignalRunResult:
    return await signal_api.get_signal_run(db, caller=caller, run_id=run_id)


@router.get("", response_model=SignalListResponse)
async def list_company_signals(
    domain: str = Query(..., min_length=1, max_length=253),
    limit: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(None, max_length=512),
    include_invalidated: bool = Query(False),
    current_only: bool = Query(False),
    caller: ServiceCaller = Depends(read_access),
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


@router.get("/feed", response_model=SignalFeedResponse)
async def signal_feed(
    limit: int = Query(100, ge=1, le=MAX_FEED_PAGE_SIZE),
    cursor: str | None = Query(None, max_length=512),
    since: datetime | None = Query(None),
    caller: ServiceCaller = Depends(read_access),
    db: AsyncSession = Depends(get_db),
) -> SignalFeedResponse:
    """Active signals across every company, oldest written first, after
    `cursor` or from `since` on. Public facts only; each says whether it is
    current now."""
    return await signal_api.signal_feed(db, limit=limit, cursor=cursor, since=since)
