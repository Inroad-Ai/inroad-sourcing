"""What a build of one industry is doing right now, for the page that waits
on it. Kept in Redis for an hour: it is only useful while the build runs."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.logging import exception_fields

logger = logging.getLogger(__name__)

TTL_SECONDS = 3600


class IndustryProgress(BaseModel):
    """step: search (the one seed), then the refresh stages by name."""

    step: str
    searches_done: int | None = None
    searches_total: int | None = None
    found_search: int | None = None
    found_wikidata: int | None = None
    news_done: int | None = None
    news_total: int | None = None
    news_found: int | None = None
    candidates: int | None = None
    sites_read: int | None = None
    sites_total: int | None = None
    companies: int | None = None
    problems: int | None = None
    people: int | None = None
    news: int | None = None


def key(slug: str) -> str:
    return f"industry_explore:progress:{slug}"


async def write(redis: Any, slug: str, progress: IndustryProgress) -> None:
    try:
        await redis.set(key(slug), progress.model_dump_json(exclude_none=True), ex=TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 - progress never stops a build
        logger.warning(
            "industry_progress.write_failed",
            extra={"extra_fields": {"industry": slug, **exception_fields(exc)}},
        )


async def read(redis: Any, slug: str) -> IndustryProgress | None:
    try:
        raw = await redis.get(key(slug))
    except Exception:  # noqa: BLE001 - no progress is shown rather than an error
        return None
    if not raw:
        return None
    try:
        return IndustryProgress.model_validate_json(raw)
    except ValidationError:
        return None


async def clear(redis: Any, slug: str) -> None:
    try:
        await redis.delete(key(slug))
    except Exception:  # noqa: BLE001
        return
