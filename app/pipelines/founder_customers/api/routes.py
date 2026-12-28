"""HTTP layer for /v1/customer-searches. authentication with the
research scopes and caller allow-lists, then the per-caller quota, then the
body. No business logic here; see service.py."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.company_research import get_caller_quota
from app.core.caller_quota import CallerQuota
from app.core.database import get_db
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.pipelines.founder_customers.api import service
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchRequest,
    CustomerSearchResult,
)

router = APIRouter(prefix="/v1/customer-searches", tags=["customer-searches"])

_collect_caller = require_service_caller(
    ServiceScope.RESEARCH_COLLECT, lambda: settings.research_collect_callers
)
_read_caller = require_service_caller(
    ServiceScope.RESEARCH_READ, lambda: settings.research_read_callers
)


async def collect_access(
    caller: ServiceCaller = Depends(_collect_caller),
    quota: CallerQuota | None = Depends(get_caller_quota),
) -> ServiceCaller:
    await service.enforce_quota(quota, caller)
    return caller


@router.post(
    "",
    response_model=CustomerSearchResult,
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": CustomerSearchRequest.model_json_schema()}},
        }
    },
)
async def create_customer_search(
    request: Request,
    caller: ServiceCaller = Depends(collect_access),
    db: AsyncSession = Depends(get_db),
) -> CustomerSearchResult:
    """Starts a search (idempotent per request_id) and returns at once; poll
    GET /{id}. The body is read after authentication, like the other runs."""
    try:
        body = CustomerSearchRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError(errors) from None
    return await service.start_search(db, caller=caller, body=body)


# Stopping spends nothing, so it is not counted against the create quota.
@router.post("/{search_id}/cancel", response_model=CustomerSearchResult, status_code=202)
async def cancel_customer_search(
    search_id: UUID,
    caller: ServiceCaller = Depends(_collect_caller),
    db: AsyncSession = Depends(get_db),
) -> CustomerSearchResult:
    return await service.cancel_search(db, caller=caller, search_id=search_id)


@router.get("/{search_id}", response_model=CustomerSearchResult)
async def get_customer_search(
    search_id: UUID,
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> CustomerSearchResult:
    return await service.get_search(db, caller=caller, search_id=search_id)
