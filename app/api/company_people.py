"""HTTP layer for /v1/company-people (PR #8 Stage 5, docs/people/DESIGN.md
sections 11 and 22.3). Domain-scoped only: no search by name, email or
profile URL, no bulk export, no delete.

Every route resolves, in this order, and stops at the first refusal:
1. A-03 service authentication for the route's scope
   (app/core/service_auth). A-03 does not exist yet, so today every
   request ends here with 503 `service_auth_unavailable`, before any
   header is parsed, any flag is read or the database is touched.
2. The people flags - only after authentication; they can refuse, never
   admit.
3. The per-caller quota, keyed by the authenticated service.
Then the service call. No business logic or database access here."""

from __future__ import annotations

from typing import Any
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
from app.schemas.company_people import CompanyPeopleResponse, PeopleRunRequest, PeopleRunResult
from app.services import people_api
from app.services.people_api import MAX_PAGE_SIZE, QuotaBucket
from app.services.people_dispatch import Enqueue

router = APIRouter(prefix="/v1/company-people", tags=["company-people"])

_collect_caller = require_service_caller(
    ServiceScope.PEOPLE_COLLECT, lambda: settings.people_collect_callers
)
_read_caller = require_service_caller(
    ServiceScope.PEOPLE_READ, lambda: settings.people_read_callers
)


def get_caller_quota() -> CallerQuota | None:
    try:
        return CallerQuota(get_redis_pool())
    except RuntimeError:  # pool not started: no quota backend, so refuse
        return None


def get_enqueue() -> Enqueue:
    async def enqueue(name: str, run_id: str, job_id: str) -> Any:
        return await get_redis_pool().enqueue_job(name, run_id, _job_id=job_id)

    return enqueue


async def _collect_access(
    caller: ServiceCaller = Depends(_collect_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    people_api.require_collection_enabled()
    await people_api.enforce_quota(quota, QuotaBucket.RUN_CREATE, caller)
    return caller


async def _status_access(
    caller: ServiceCaller = Depends(_collect_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    people_api.require_collection_enabled()
    await people_api.enforce_quota(quota, QuotaBucket.RUN_STATUS, caller)
    return caller


async def _read_access(
    caller: ServiceCaller = Depends(_read_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    people_api.require_read_enabled()
    await people_api.enforce_quota(quota, QuotaBucket.READ, caller)
    return caller


@router.post(
    "/runs",
    response_model=PeopleRunResult,
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": PeopleRunRequest.model_json_schema()}},
        }
    },
)
async def request_people_collection(
    request: Request,
    caller: ServiceCaller = Depends(_collect_access),
    enqueue: Enqueue = Depends(get_enqueue),
    db: AsyncSession = Depends(get_db),
) -> PeopleRunResult:
    """Request a people collection run for one company domain. The same
    request_id from the same service returns the existing run.

    The body is read here, after authentication: declared as a parameter,
    FastAPI would decode it first and answer an unauthenticated malformed
    request with 422 instead of the auth refusal."""
    try:
        body = PeopleRunRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        # No `input`: for unparseable JSON it is the raw body as bytes, which the
        # error response cannot serialize, and it would echo the body back.
        raise RequestValidationError(exc.errors(include_url=False, include_input=False)) from None
    return await people_api.start_people_run(
        db, caller=caller, domain=body.domain, request_id=body.request_id, enqueue=enqueue
    )


@router.get("/runs/{run_id}", response_model=PeopleRunResult)
async def get_people_run(
    run_id: UUID,
    caller: ServiceCaller = Depends(_status_access),
    db: AsyncSession = Depends(get_db),
) -> PeopleRunResult:
    """A run's state. No personal data. Another service's run is 404."""
    return await people_api.get_people_run(db, caller=caller, run_id=run_id)


@router.get("", response_model=CompanyPeopleResponse)
async def list_company_people(
    domain: str = Query(..., min_length=1, max_length=253),
    limit: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(None, max_length=512),
    caller: ServiceCaller = Depends(_read_access),
    db: AsyncSession = Depends(get_db),
) -> CompanyPeopleResponse:
    """People a company's own site currently lists, with their current
    affiliations, roles and published channels, provenance and dates."""
    return await people_api.read_company_people(db, domain=domain, limit=limit, cursor=cursor)
