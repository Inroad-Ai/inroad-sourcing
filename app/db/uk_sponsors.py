from __future__ import annotations

from dataclasses import asdict
from datetime import date

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.discovery.uk_sponsor_register import SponsorRow
from app.models.uk_sponsor import UkLicensedSponsor

_CHUNK = 2000  # rows x 7 columns stays far under asyncpg's 32767 bind limit


async def current_register_date(db: AsyncSession) -> date | None:
    return await db.scalar(select(func.max(UkLicensedSponsor.register_date)))


async def replace_register(
    db: AsyncSession, *, rows: list[SponsorRow], register_date: date | None
) -> None:
    """The whole register in one transaction: readers see the old one or
    the new one, never a mix. Does not commit."""
    await db.execute(delete(UkLicensedSponsor))
    values = [{**asdict(row), "register_date": register_date} for row in rows]
    for start in range(0, len(values), _CHUNK):
        await db.execute(insert(UkLicensedSponsor), values[start : start + _CHUNK])


async def is_licensed(db: AsyncSession, *, name_keys: list[str]) -> bool:
    if not name_keys:
        return False
    found = await db.scalar(
        select(UkLicensedSponsor.id).where(UkLicensedSponsor.name_keys.overlap(name_keys)).limit(1)
    )
    return found is not None
