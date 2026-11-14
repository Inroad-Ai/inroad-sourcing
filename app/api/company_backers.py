"""HTTP layer for /v1/company-backers: which investors list a company on
their own portfolio pages. Public facts, signals read scope."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import AppError
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.db import portfolio as portfolio_db
from app.domain.investors import BY_SLUG
from app.schemas.company_backers import Backer, CompanyBackers, CompanyBackersResponse

router = APIRouter(prefix="/v1/company-backers", tags=["company-backers"])

MAX_DOMAINS = 100
_read_caller = require_service_caller(
    ServiceScope.SIGNALS_READ, lambda: settings.signal_read_callers
)


@router.get("", response_model=CompanyBackersResponse)
async def company_backers(
    domain: list[str] = Query(..., description="Company domains, repeated."),
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> CompanyBackersResponse:
    """For each domain, the investors whose portfolio page lists it now."""
    domains = sorted({d.strip().lower() for d in domain if d.strip()})
    if len(domains) > MAX_DOMAINS:
        raise AppError("too_many_domains", f"at most {MAX_DOMAINS} domains", status_code=422)
    found = await portfolio_db.backers(db, domains=domains)
    return CompanyBackersResponse(
        items=[
            CompanyBackers(
                domain=d,
                backers=[
                    Backer(slug=s, name=BY_SLUG[s].name, portfolio_url=BY_SLUG[s].portfolio_url)
                    for s in found.get(d, [])
                    if s in BY_SLUG
                ],
            )
            for d in domains
        ]
    )
