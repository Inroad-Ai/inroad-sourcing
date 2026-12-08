"""HTTP layer for /v1/job-index/search: postings already in the index, found
by a chip's filters. Research read scope. No business logic here; see
services/job_index_search.py."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.job_index_search import JobIndexSearchRequest, JobIndexSearchResponse
from app.services import job_index_search

router = APIRouter(prefix="/v1/job-index", tags=["job-index"])

_read_caller = require_service_caller(
    ServiceScope.RESEARCH_READ, lambda: settings.research_read_callers
)


@router.post("/search", response_model=JobIndexSearchResponse)
async def search_job_index(
    body: JobIndexSearchRequest,
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> JobIndexSearchResponse:
    return await job_index_search.search(db, body)
