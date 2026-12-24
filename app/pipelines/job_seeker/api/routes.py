"""HTTP layer for the opportunity index: search it, and see what it holds.
Research-read scope, like the other reads over stored data. No logic here;
see services/search.py."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import AppError
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.pipelines.job_seeker.schemas.search import (
    CoverageResponse,
    OpportunityRequest,
    OpportunityResponse,
)
from app.pipelines.job_seeker.services import search as search_service

router = APIRouter(tags=["opportunities"])

_read_caller = require_service_caller(
    ServiceScope.RESEARCH_READ, lambda: settings.research_read_callers
)


def _require_enabled() -> None:
    if not settings.opportunity_index_enabled:
        raise AppError(
            "opportunity_index_disabled",
            "The opportunity index is not enabled.",
            status_code=503,
        )


@router.post("/v1/opportunities/search", response_model=OpportunityResponse)
async def search_opportunities(
    body: OpportunityRequest,
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> OpportunityResponse:
    """Companies that may be hiring for the roles asked, each with its
    evidence and a tier: an opening read from its own board, a hiring post, or
    fresh funding. A read of what is stored: it fetches nothing."""
    _require_enabled()
    return await search_service.search(db, body)


@router.get("/v1/opportunities/coverage", response_model=CoverageResponse)
async def opportunity_coverage(
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> CoverageResponse:
    """Active evidence by country and tier, and how far each projection has
    read: what the index can answer for a place."""
    _require_enabled()
    return await search_service.coverage(db)
