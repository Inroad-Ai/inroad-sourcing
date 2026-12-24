from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.pipelines.industry_explore.models.industry_news_hit import IndustryNewsHit
from app.pipelines.industry_explore.steps.seed.news import NewsHit


async def store(db: AsyncSession, *, slug: str, hits: Sequence[NewsHit]) -> int:
    if not hits:
        return 0
    rows = [
        {
            "industry_slug": slug,
            "kind": h.kind,
            "url": h.url,
            "host": h.host,
            "title": h.title,
            "description": h.description,
            "happened_on": h.happened_on,
            "dated": h.dated,
            "query": h.query,
        }
        for h in hits
    ]
    result = await db.execute(
        insert(IndustryNewsHit)
        .values(rows)
        .on_conflict_do_nothing(constraint="industry_news_hits_url_key")
        .returning(IndustryNewsHit.id)
    )
    stored = len(result.all())
    await db.commit()
    return stored


async def count(db: AsyncSession, *, slug: str) -> int:
    return (
        await db.scalar(
            select(func.count())
            .select_from(IndustryNewsHit)
            .where(IndustryNewsHit.industry_slug == slug)
        )
        or 0
    )


async def since(db: AsyncSession, *, slug: str, day: date) -> list[IndustryNewsHit]:
    rows = await db.scalars(
        select(IndustryNewsHit)
        .where(IndustryNewsHit.industry_slug == slug, IndustryNewsHit.happened_on >= day)
        .order_by(IndustryNewsHit.happened_on.desc(), IndustryNewsHit.id)
    )
    return list(rows)
