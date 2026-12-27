"""The only SQL for pages we read and facts found on them."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.register_discovery import EXPLORE_ONLY_SOURCES
from app.models.register_discovery import RegisterDiscovery
from app.models.web_finding import WebFinding
from app.models.web_page import WebPage


async def get_page(db: AsyncSession, url: str) -> WebPage | None:
    return await db.scalar(select(WebPage).where(WebPage.url == url))


async def upsert_page(
    db: AsyncSession, *, url: str, domain: str, title: str | None, text: str, read_at: datetime
) -> None:
    values = {"url": url, "domain": domain, "title": title, "text": text, "read_at": read_at}
    statement = insert(WebPage).values(values)
    await db.execute(
        statement.on_conflict_do_update(
            constraint="web_pages_url_key",
            set_={k: statement.excluded[k] for k in ("title", "text", "read_at")},
        )
    )


async def insert_finding(db: AsyncSession, values: dict[str, str | None]) -> None:
    await db.execute(
        insert(WebFinding).values(values).on_conflict_do_nothing(constraint="web_findings_once_key")
    )


async def held_domains(
    db: AsyncSession, domains: list[str], *, ignoring: str | None = None
) -> set[str]:
    query = select(RegisterDiscovery.domain).where(RegisterDiscovery.domain.in_(domains))
    # Explore's own leads are never processed, so they must not keep another
    # source from adding the same domain.
    if ignoring not in EXPLORE_ONLY_SOURCES:
        query = query.where(RegisterDiscovery.source.not_in(EXPLORE_ONLY_SOURCES))
    if ignoring:
        query = query.where(RegisterDiscovery.source != ignoring)
    return {d for d in await db.scalars(query) if d}
