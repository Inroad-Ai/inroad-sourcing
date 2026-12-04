"""HTTP layer for /v1/visa-sponsors: which known companies are on a visa
sponsor register, for readers that match them against their own data.
Signals read scope. No business logic here; see services/visa_sponsors.py."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.schemas.visa_sponsors import VisaSponsorDomainsResponse
from app.services import visa_sponsors

MAX_LIMIT = 5000

router = APIRouter(prefix="/v1/visa-sponsors", tags=["visa-sponsors"])

_read_caller = require_service_caller(
    ServiceScope.SIGNALS_READ, lambda: settings.signal_read_callers
)


@router.get("/domains", response_model=VisaSponsorDomainsResponse)
async def visa_sponsor_domains(
    register: Literal["uk_sponsor", "nl_sponsor"] = Query(...),
    limit: int = Query(500, ge=1, le=MAX_LIMIT),
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> VisaSponsorDomainsResponse:
    return await visa_sponsors.domains(db, register=register, limit=limit)
