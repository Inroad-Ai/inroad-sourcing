"""Which known companies are on a visa sponsor register. The match is by
name: a domain's first label ("monzo.com") or a register lead's company
name, against the register's name keys."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import register_discoveries as register_db
from app.db import uk_sponsors as uk_db
from app.discovery import uk_sponsor_register
from app.schemas.visa_sponsors import VisaSponsorDomainsResponse

LEAD_SCAN = 20000


async def domains(db: AsyncSession, *, register: str, limit: int) -> VisaSponsorDomainsResponse:
    """Sorted, capped at `limit`. The NL register has no data yet, so it
    answers an empty list."""
    if register != "uk_sponsor":
        return VisaSponsorDomainsResponse(domains=[], register=register)
    found = set(await uk_db.domains_named_like_sponsors(db))
    found |= await _from_leads(db)
    return VisaSponsorDomainsResponse(domains=sorted(found)[:limit], register=register)


async def _from_leads(db: AsyncSession) -> set[str]:
    by_key: dict[str, set[str]] = {}
    for domain, name in await register_db.resolved_leads(db, LEAD_SCAN):
        for key in uk_sponsor_register.name_keys(name):
            by_key.setdefault(key, set()).add(domain.lower())
    licensed = await uk_db.licensed_keys(db, sorted(by_key))
    return {domain for key in licensed for domain in by_key[key]}
