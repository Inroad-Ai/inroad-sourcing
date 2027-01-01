"""Caller-facing company discovery: per-caller quota, idempotent run
creation and dispatch, and reading a caller's own run. The work itself is
the discover_companies job (app/jobs/discover_companies.py)."""

from __future__ import annotations

import logging
from datetime import timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.caller_quota import CallerQuota, QuotaExceededError, QuotaLimit, QuotaUnavailableError
from app.core.errors import AppError
from app.core.partial_results import PartialResults
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller
from app.core.settings import settings
from app.db import company_discovery_run as discovery_db
from app.domain.company_discovery import DISCOVERY_JOB_NAME, discovery_job_id
from app.models.company_discovery_run import CompanyDiscoveryRun
from app.schemas.company_discovery import (
    CompanyDiscoveryRequest,
    CompanyDiscoveryResult,
    DiscoveredCompany,
)
from app.schemas.research_run import ResearchRunError, ResearchRunStatus
from app.utils.domain import research_target

logger = logging.getLogger(__name__)

_RUNNING = {ResearchRunStatus.pending, ResearchRunStatus.running}
# What a running discovery has proven so far; the job writes it, the read returns it.
discovery_partial = PartialResults("company-discovery", DiscoveredCompany)
_NOT_FOUND = AppError("discovery_run_not_found", "Discovery run not found", status_code=404)
_DISABLED = AppError("discovery_disabled", "Company discovery is turned off.", status_code=503)
_QUOTA_UNAVAILABLE = AppError(
    "quota_unavailable", "Request quotas cannot be checked right now.", status_code=503
)


async def enforce_quota(quota: CallerQuota | None, caller: ServiceCaller) -> None:
    if quota is None:
        raise _QUOTA_UNAVAILABLE
    limit = QuotaLimit(
        "discovery_run_create", settings.company_discovery_quota_runs_per_hour, timedelta(hours=1)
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


async def start_discovery(
    db: AsyncSession, *, caller: ServiceCaller, body: CompanyDiscoveryRequest
) -> CompanyDiscoveryResult:
    if not settings.company_discovery_enabled:
        raise _DISABLED
    request = body.model_dump(exclude={"request_id"})
    request["exclude_domains"] = sorted(
        {d for d in (research_target(x) for x in body.exclude_domains) if d}
    )
    run, created = await discovery_db.create_or_get_existing(
        db, caller_service=caller.service, request_id=body.request_id, request=request
    )
    if created:
        try:
            await get_redis_pool().enqueue_job(
                DISCOVERY_JOB_NAME, str(run.id), _job_id=discovery_job_id(run.id, run.attempt)
            )
        except Exception:
            logger.exception(
                "discovery.dispatch_failed", extra={"extra_fields": {"run": str(run.id)}}
            )
            await discovery_db.mark_dispatch_failed(db, run_id=run.id)
            refreshed = await discovery_db.get_for_caller(
                db, caller_service=caller.service, run_id=run.id
            )
            assert refreshed is not None
            run = refreshed
    logger.info(
        "discovery.accepted",
        extra={"extra_fields": {"run": str(run.id), "caller": caller.service, "created": created}},
    )
    return to_result(run)


async def get_discovery(
    db: AsyncSession, *, caller: ServiceCaller, run_id: UUID
) -> CompanyDiscoveryResult:
    run = await discovery_db.get_for_caller(db, caller_service=caller.service, run_id=run_id)
    if run is None:
        raise _NOT_FOUND
    result = to_result(run)
    if result.status in _RUNNING:
        try:
            result.partial_candidates = await discovery_partial.read(get_redis_pool(), str(run.id))
        except Exception:  # noqa: BLE001 - a preview; the run reads without it
            logger.warning("discovery.partial_unreadable")
    return result


def to_result(run: CompanyDiscoveryRun) -> CompanyDiscoveryResult:
    result = run.result or {}
    return CompanyDiscoveryResult(
        id=run.id,
        request_id=run.request_id,
        status=ResearchRunStatus(run.status),
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        error=(
            ResearchRunError(code=run.error_code, message=run.error_message or "")
            if run.error_code
            else None
        ),
        candidates=[
            DiscoveredCompany.model_validate(c)
            for c in result.get("candidates", [])
            if c.get("domain")
        ],
        queries=result.get("queries", []),
        hits_seen=result.get("hits_seen", 0),
        rejected=result.get("rejected", {}),
        usage=result.get("usage"),
        warnings=result.get("warnings", []),
        timings=result.get("timings", []),
    )
