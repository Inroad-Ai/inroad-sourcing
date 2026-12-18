"""Reads for /v1/industries: only published versions, never a held one."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.pipelines.industry_explore.db import refresh as refresh_db
from app.pipelines.industry_explore.models.industry_refresh import IndustryRefresh
from app.pipelines.industry_explore.schemas.package import (
    IndustryDetail,
    IndustryPackage,
    IndustryVersion,
    IndustryVersionList,
    Totals,
)


def _version(row: IndustryRefresh) -> IndustryVersion:
    totals = row.totals or {}
    return IndustryVersion(
        slug=row.industry_slug,
        name=(row.result or {}).get("name", row.industry_slug),
        version=row.version or 0,
        published_at=row.published_at or row.completed_at or row.created_at,
        totals=Totals(
            companies=totals.get("companies", 0),
            funding_rounds_12m=totals.get("funding_rounds_12m", 0),
            problems=totals.get("problems", 0),
        ),
    )


async def list_industries(db: AsyncSession) -> IndustryVersionList:
    rows = await refresh_db.latest_published_all(db)
    return IndustryVersionList(industries=[_version(row) for row in rows])


async def get_industry(db: AsyncSession, *, slug: str) -> IndustryDetail:
    row = await refresh_db.latest_published(db, industry_slug=slug)
    if row is None or row.result is None:
        raise AppError(
            "industry_not_found", "No published version of this industry.", status_code=404
        )
    version = _version(row)
    return IndustryDetail(
        **version.model_dump(), package=IndustryPackage.model_validate(row.result)
    )
