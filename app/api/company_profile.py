"""HTTP layer for /v1/company-profile: one company's name and description
from its own homepage. Research read scope, same quota as other reads."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.api.company_research import read_access
from app.core.service_auth import ServiceCaller
from app.net.fetcher import SafeFetcher
from app.schemas.company_profile import CompanyProfile
from app.services import company_profile as company_profile_service
from app.services.company_profile import POLICY

router = APIRouter(prefix="/v1/company-profile", tags=["company-profile"])


def get_fetcher() -> SafeFetcher:
    return SafeFetcher(POLICY)


@router.get("", response_model=CompanyProfile)
async def company_profile(
    domain: str = Query(..., max_length=253),
    caller: ServiceCaller = Depends(read_access),
    fetcher: SafeFetcher = Depends(get_fetcher),
) -> CompanyProfile:
    try:
        return await company_profile_service.read_company_profile(domain, fetcher)
    finally:
        await fetcher.aclose()
