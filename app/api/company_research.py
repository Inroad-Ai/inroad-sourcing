"""HTTP layer for the company-research run endpoints. Trusted-network only
for now - see CLAUDE.md's Security boundary section. No business logic or
direct DB access here; that lives in services/research_run.py."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.research_run import CompanyResearchRequest, CompanyResearchResult
from app.services import research_run as research_run_service

router = APIRouter(prefix="/v1/company-research", tags=["company-research"])


@router.post("", response_model=CompanyResearchResult, status_code=202)
async def create_company_research(
    body: CompanyResearchRequest,
    db: AsyncSession = Depends(get_db),
) -> CompanyResearchResult:
    """Creates a sourcing research run and enqueues the placeholder job,
    then returns immediately. A repeated call with the same request_id
    returns the existing run instead of creating a second one."""
    return await research_run_service.start_research_run(
        db, domain=body.domain, request_id=body.request_id
    )


@router.get("/{run_id}", response_model=CompanyResearchResult)
async def get_company_research(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> CompanyResearchResult:
    return await research_run_service.get_research_run(db, run_id=run_id)
