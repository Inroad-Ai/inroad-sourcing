"""Caller-facing customer search: per-caller quota, idempotent search
creation and dispatch, and reading a caller's own search. The work itself is
the find_customers job (app/pipelines/founder_customers/jobs/find_customers.py)."""

from __future__ import annotations

import logging
from datetime import timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.caller_quota import CallerQuota, QuotaExceededError, QuotaLimit, QuotaUnavailableError
from app.core.errors import AppError
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller
from app.core.settings import settings
from app.pipelines.founder_customers.core import cancel, live, progress
from app.pipelines.founder_customers.core.policy import (
    CUSTOMER_SEARCH_JOB_NAME,
    customer_search_job_id,
)
from app.pipelines.founder_customers.db import customer_search as search_db
from app.pipelines.founder_customers.models.customer_search import CustomerSearch
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchRequest,
    CustomerSearchResult,
    FoundCompetitor,
    FoundCustomer,
    FoundInvestor,
)
from app.schemas.research_run import ResearchRunError, ResearchRunStatus

logger = logging.getLogger(__name__)

_NOT_FOUND = AppError("customer_search_not_found", "Customer search not found", status_code=404)
_DISABLED = AppError("customer_search_disabled", "Customer search is turned off.", status_code=503)
_QUOTA_UNAVAILABLE = AppError(
    "quota_unavailable", "Request quotas cannot be checked right now.", status_code=503
)
_CANNOT_STOP = AppError(
    "customer_search_not_stoppable", "The search cannot be stopped right now.", status_code=503
)
_UNFINISHED = (ResearchRunStatus.pending, ResearchRunStatus.running)


async def enforce_quota(quota: CallerQuota | None, caller: ServiceCaller) -> None:
    if quota is None:
        raise _QUOTA_UNAVAILABLE
    limit = QuotaLimit(
        "customer_search_create", settings.customer_search_quota_runs_per_hour, timedelta(hours=1)
    )
    try:
        await quota.consume(limit, caller.service)
    except QuotaUnavailableError:
        raise _QUOTA_UNAVAILABLE from None
    except QuotaExceededError as exc:
        raise AppError(
            "quota_exceeded",
            "Request quota exceeded for this service.",
            status_code=429,
            details={"retry_after_seconds": exc.retry_after_seconds},
        ) from None


async def start_search(
    db: AsyncSession, *, caller: ServiceCaller, body: CustomerSearchRequest
) -> CustomerSearchResult:
    if not settings.customer_search_enabled:
        raise _DISABLED
    search, created = await search_db.create_or_get_existing(
        db,
        caller_service=caller.service,
        request_id=body.request_id,
        brief=body.model_dump(mode="json", exclude={"request_id"}),
    )
    if created:
        try:
            await get_redis_pool().enqueue_job(
                CUSTOMER_SEARCH_JOB_NAME,
                str(search.id),
                _job_id=customer_search_job_id(search.id, search.attempt),
            )
        except Exception:
            logger.exception(
                "customer_search.dispatch_failed",
                extra={"extra_fields": {"search": str(search.id)}},
            )
            await search_db.mark_dispatch_failed(db, search_id=search.id)
            refreshed = await search_db.get_for_caller(
                db, caller_service=caller.service, search_id=search.id
            )
            assert refreshed is not None
            search = refreshed
    logger.info(
        "customer_search.accepted",
        extra={
            "extra_fields": {"search": str(search.id), "caller": caller.service, "created": created}
        },
    )
    return to_result(search)


async def cancel_search(
    db: AsyncSession, *, caller: ServiceCaller, search_id: UUID
) -> CustomerSearchResult:
    """Asks a queued or running search to stop, so it spends nothing more. It
    ends soon after. A finished search is returned as it is."""
    search = await search_db.get_for_caller(db, caller_service=caller.service, search_id=search_id)
    if search is None:
        raise _NOT_FOUND
    if ResearchRunStatus(search.status) in _UNFINISHED:
        try:
            await cancel.request(get_redis_pool(), str(search.id))
        except Exception:
            logger.warning("customer_search.cancel_unavailable")
            raise _CANNOT_STOP from None
    return to_result(search)


async def get_search(
    db: AsyncSession, *, caller: ServiceCaller, search_id: UUID
) -> CustomerSearchResult:
    search = await search_db.get_for_caller(db, caller_service=caller.service, search_id=search_id)
    if search is None:
        raise _NOT_FOUND
    result = to_result(search)
    try:
        result.progress = await progress.read(get_redis_pool(), str(search.id))
    except Exception:  # noqa: BLE001 - progress is a view; the search reads without it
        logger.warning("customer_search.progress_unreadable")
    if result.status == ResearchRunStatus.running:
        result.customers = await _checked_so_far(search)
        result.competitors, result.investors = await _market_so_far(search)
    return result


async def _checked_so_far(search: CustomerSearch) -> list[FoundCustomer]:
    """While a search runs, the customers it has checked so far. The final
    list replaces them when it completes."""
    try:
        return await live.load(get_redis_pool(), str(search.id), search.attempt)
    except Exception:  # noqa: BLE001 - a view; the search reads without it
        logger.warning("customer_search.live_customers_unreadable")
        return []


async def _market_so_far(
    search: CustomerSearch,
) -> tuple[list[FoundCompetitor], list[FoundInvestor]]:
    try:
        return await live.load_market(get_redis_pool(), str(search.id), search.attempt)
    except Exception:  # noqa: BLE001 - a view; the search reads without it
        logger.warning("customer_search.live_market_unreadable")
        return [], []


def to_result(search: CustomerSearch) -> CustomerSearchResult:
    result = search.result or {}
    return CustomerSearchResult(
        id=search.id,
        request_id=search.request_id,
        status=ResearchRunStatus(search.status),
        created_at=search.created_at,
        started_at=search.started_at,
        completed_at=search.completed_at,
        error=(
            ResearchRunError(code=search.error_code, message=search.error_message or "")
            if search.error_code
            else None
        ),
        competitors=[FoundCompetitor.model_validate(c) for c in result.get("competitors", [])],
        investors=[FoundInvestor.model_validate(i) for i in result.get("investors", [])],
        customers=[FoundCustomer.model_validate(c) for c in result.get("customers", [])],
        candidates_seen=result.get("candidates_seen", 0),
        removed=result.get("removed", {}),
        usage=result.get("usage"),
        notes=result.get("notes", []),
        timings=result.get("timings", []),
    )
