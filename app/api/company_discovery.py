"""HTTP layer for /v1/company-discovery. A-03 authentication with the
research scopes and caller allow-lists, then the per-caller quota, then the
body. No business logic here; see services/company_discovery_api.py."""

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
from app.schemas.company_discovery import CompanyDiscoveryRequest, CompanyDiscoveryResult
from app.services import company_discovery_api as service

router = APIRouter(prefix="/v1/company-discovery", tags=["company-discovery"])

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
    response_model=CompanyDiscoveryResult,
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": CompanyDiscoveryRequest.model_json_schema()}
            },
        }
    },
)
async def create_company_discovery(
    request: Request,
    caller: ServiceCaller = Depends(collect_access),
    db: AsyncSession = Depends(get_db),
) -> CompanyDiscoveryResult:
    """Starts a discovery run (idempotent per request_id) and returns at
    once; poll GET /{id}. The body is read after authentication, like
    /v1/company-research."""
    try:
        body = CompanyDiscoveryRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        # No context: a validator's ctx holds the exception object itself.
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError(errors) from None
    return await service.start_discovery(db, caller=caller, body=body)


@router.get("/{run_id}", response_model=CompanyDiscoveryResult)
async def get_company_discovery(
    run_id: UUID,
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> CompanyDiscoveryResult:
    return await service.get_discovery(db, caller=caller, run_id=run_id)
