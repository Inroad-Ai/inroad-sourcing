"""HTTP layer for the company-research run endpoints. Each route resolves,
in this order, and stops at the first refusal: A-03 service authentication
for its scope (503 with no keys configured), then the per-caller quota, then
the request body and the service call. The run's owner is always the
authenticated caller, never a value from the request. No business logic or direct DB access
here; that lives in services/research_run.py."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.caller_quota import CallerQuota
from app.core.database import get_db
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.research_dossier import CompanyResearchDossier
from app.schemas.research_run import (
    CompanyResearchRequest,
    CompanyResearchResult,
    CompanyResearchResults,
)
from app.services import research_dossier as research_dossier_service
from app.services import research_run as research_run_service
from app.services.research_run import ResearchQuotaBucket

router = APIRouter(prefix="/v1/company-research", tags=["company-research"])

_collect_caller = require_service_caller(
    ServiceScope.RESEARCH_COLLECT, lambda: settings.research_collect_callers
)
_read_caller = require_service_caller(
    ServiceScope.RESEARCH_READ, lambda: settings.research_read_callers
)


def get_caller_quota() -> CallerQuota | None:
    try:
        return CallerQuota(get_redis_pool(), key_prefix="sourcing:research:quota")
    except RuntimeError:  # pool not started: no quota backend, so refuse
        return None


async def collect_access(
    caller: ServiceCaller = Depends(_collect_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    await research_run_service.enforce_quota(quota, ResearchQuotaBucket.RUN_CREATE, caller)
    return caller


async def read_access(
    caller: ServiceCaller = Depends(_read_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    await research_run_service.enforce_quota(quota, ResearchQuotaBucket.RUN_STATUS, caller)
    return caller


@router.post(
    "",
    response_model=CompanyResearchResult,
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": CompanyResearchRequest.model_json_schema()}},
        }
    },
)
async def create_company_research(
    request: Request,
    caller: ServiceCaller = Depends(collect_access),
    db: AsyncSession = Depends(get_db),
) -> CompanyResearchResult:
    """Creates a sourcing research run and enqueues its job, then returns
    immediately. A repeated call with the same request_id returns the
    existing run instead of creating a second one.

    The body is read here, after authentication: declared as a parameter,
    FastAPI would decode it first and answer an unauthenticated malformed
    request with 422 instead of the auth refusal."""
    try:
        body = CompanyResearchRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        # No `input`: for unparseable JSON it is the raw body as bytes, which the
        # error response cannot serialize, and it would echo the body back.
        raise RequestValidationError(exc.errors(include_url=False, include_input=False)) from None
    return await research_run_service.start_research_run(
        db,
        caller=caller,
        domain=body.domain,
        request_id=body.request_id,
        max_age_seconds=body.max_age_seconds,
    )


@router.get("/{run_id}", response_model=CompanyResearchResult)
async def get_company_research(
    run_id: UUID,
    caller: ServiceCaller = Depends(read_access),
    db: AsyncSession = Depends(get_db),
) -> CompanyResearchResult:
    return await research_run_service.get_research_run(db, caller=caller, run_id=run_id)


@router.get("/{run_id}/results", response_model=CompanyResearchResults)
async def get_company_research_results(
    run_id: UUID,
    caller: ServiceCaller = Depends(read_access),
    db: AsyncSession = Depends(get_db),
) -> CompanyResearchResults:
    """A completed run's facts, each with its evidence excerpts and source
    page, plus the pages fetched. 409 until the run is completed."""
    return await research_run_service.get_research_results(db, caller=caller, run_id=run_id)


@router.get("/{run_id}/dossier", response_model=CompanyResearchDossier)
async def get_company_research_dossier(
    run_id: UUID,
    caller: ServiceCaller = Depends(read_access),
    db: AsyncSession = Depends(get_db),
) -> CompanyResearchDossier:
    """The structured result (schema version 2): facts by category,
    products, leaders, hiring and job openings, coverage, freshness, partial
    failures and provider usage. 409 until the run is completed."""
    return await research_dossier_service.get_research_dossier(db, caller=caller, run_id=run_id)


@router.post("/{run_id}/retry", response_model=CompanyResearchResult, status_code=202)
async def retry_company_research(
    run_id: UUID,
    caller: ServiceCaller = Depends(collect_access),
    db: AsyncSession = Depends(get_db),
) -> CompanyResearchResult:
    """Re-offers the caller's own run after a retryable failure, under the
    same id and request_id. Counts against the run-creation quota."""
    return await research_run_service.retry_research_run(db, caller=caller, run_id=run_id)
