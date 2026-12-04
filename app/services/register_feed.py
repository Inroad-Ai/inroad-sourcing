"""Read side of the register leads: which companies a register named."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import register_discoveries as register_db
from app.schemas.register_discovery_feed import (
    RegisterDiscoveryFeedItem,
    RegisterDiscoveryFeedResponse,
)


async def feed(
    db: AsyncSession, *, source: str, days: int, limit: int
) -> RegisterDiscoveryFeedResponse:
    """Newest first. Only leads with a resolved domain; the rest are not
    companies yet."""
    since = datetime.now(UTC) - timedelta(days=days)
    rows = await register_db.feed(db, source=source, since=since, limit=limit)
    items = [
        RegisterDiscoveryFeedItem(
            domain=row.domain or "",
            source=row.source,
            company_name=row.company_name,
            country=row.country,
            discovered_at=row.discovered_at,
        )
        for row in rows
    ]
    return RegisterDiscoveryFeedResponse(items=items, total=len(items))
