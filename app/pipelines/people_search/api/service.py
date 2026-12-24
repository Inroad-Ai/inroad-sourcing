"""Caller-facing people search: per-caller quota, idempotent creation and
dispatch, and reading a caller's own search. The work is the find_people job."""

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
from app.pipelines.people_search.core import cancel, partial, progress
from app.pipelines.people_search.core.policy import PEOPLE_SEARCH_JOB_NAME, people_search_job_id
from app.pipelines.people_search.db import people_search as search_db
from app.pipelines.people_search.models.people_search import PeopleSearch
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.schemas.search import (
    FoundCompany,
    FoundPerson,
    PeopleSearchRequest,
    PeopleSearchResult,
)
from app.schemas.research_run import ResearchRunError, ResearchRunStatus

logger = logging.getLogger(__name__)

_RUNNING = {ResearchRunStatus.pending, ResearchRunStatus.running}
_NOT_FOUND = AppError("people_search_not_found", "People search not found", status_code=404)
_CANNOT_STOP = AppError(
    "people_search_cannot_stop", "The search cannot be stopped right now.", status_code=503
)
_DISABLED = AppError("people_search_disabled", "People search is turned off.", status_code=503)
_QUOTA_UNAVAILABLE = AppError(
    "quota_unavailable", "Request quotas cannot be checked right now.", status_code=503
)


async def enforce_quota(quota: CallerQuota | None, caller: ServiceCaller) -> None:
    if quota is None:
        raise _QUOTA_UNAVAILABLE
    limit = QuotaLimit(
        "people_search_create", settings.people_search_quota_runs_per_hour, timedelta(hours=1)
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
    db: AsyncSession, *, caller: ServiceCaller, body: PeopleSearchRequest
) -> PeopleSearchResult:
    if not settings.people_search_enabled:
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
                PEOPLE_SEARCH_JOB_NAME,
                str(search.id),
                _job_id=people_search_job_id(search.id, search.attempt),
            )
        except Exception:
            logger.exception(
                "people_search.dispatch_failed",
                extra={"extra_fields": {"search": str(search.id)}},
            )
            await search_db.mark_dispatch_failed(db, search_id=search.id)
            refreshed = await search_db.get_for_caller(
                db, caller_service=caller.service, search_id=search.id
            )
            assert refreshed is not None
            search = refreshed
    logger.info(
        "people_search.accepted",
        extra={
            "extra_fields": {"search": str(search.id), "caller": caller.service, "created": created}
        },
    )
    return to_result(search)


async def cancel_search(
    db: AsyncSession, *, caller: ServiceCaller, search_id: UUID
) -> PeopleSearchResult:
    """Asks a queued or running search to stop. It ends soon after as completed,
    with whoever it had found. A finished search is returned as it is."""
    search = await search_db.get_for_caller(db, caller_service=caller.service, search_id=search_id)
    if search is None:
        raise _NOT_FOUND
    if ResearchRunStatus(search.status) in _RUNNING:
        try:
            await cancel.request(get_redis_pool(), str(search.id))
        except Exception:
            logger.warning("people_search.cancel_unavailable")
            raise _CANNOT_STOP from None
    return to_result(search)


async def get_search(
    db: AsyncSession, *, caller: ServiceCaller, search_id: UUID
) -> PeopleSearchResult:
    search = await search_db.get_for_caller(db, caller_service=caller.service, search_id=search_id)
    if search is None:
        raise _NOT_FOUND
    result = to_result(search)
    try:
        result.progress = await progress.read(get_redis_pool(), str(search.id))
    except Exception:  # noqa: BLE001 - progress is a view; the search reads without it
        logger.warning("people_search.progress_unreadable")
    if result.status in _RUNNING:
        try:
            result.partial_people = await partial.read(get_redis_pool(), str(search.id))
        except Exception:  # noqa: BLE001 - a preview; the search reads without it
            logger.warning("people_search.partial_unreadable")
    return result


def to_result(search: PeopleSearch) -> PeopleSearchResult:
    result = search.result or {}
    return PeopleSearchResult(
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
        plan=SearchPlan.model_validate(search.plan) if search.plan else None,
        companies=[FoundCompany.model_validate(c) for c in result.get("companies", [])],
        people=[FoundPerson.model_validate(p) for p in result.get("people", [])],
        removed=result.get("removed", {}),
        notes=result.get("notes", []),
        usage=result.get("usage"),
        needs_detail=result.get("needs_detail", False),
        timings=result.get("timings", []),
    )
