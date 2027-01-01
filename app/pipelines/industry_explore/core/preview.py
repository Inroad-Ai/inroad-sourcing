"""What a build has found so far, for the page that waits on the first
version: a few of each kind, sent along with the progress and kept as short
as it. It is never the package: nothing reads it once a version is live."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from app.core.logging import exception_fields
from app.pipelines.industry_explore.core.progress import TTL_SECONDS
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.schemas.package import (
    Community,
    IndustryPreview,
    PreviewCompany,
    PreviewPart,
    PreviewProblem,
)

logger = logging.getLogger(__name__)

MAX_COMPANIES = 12
MAX_OF_EACH = 6


def _companies(state: RefreshState) -> list[PreviewCompany]:
    """The ones that belong first, then the ones whose site was just read, newest
    first: reading goes on for minutes, and the page shows new ones as they come."""
    if state.companies:
        kept = [
            PreviewCompany(
                domain=c.domain,
                name=c.name,
                one_line=c.one_line,
                sub_industry=c.sub_industry,
                checked=True,
            )
            for c in state.companies
        ]
        # The same order as while they were sorted, so a card on screen stays.
        place = {c.domain: n for n, c in enumerate(state.sorted_early)}
        kept.sort(key=lambda c: place.get(c.domain, len(place)))
        return kept[:MAX_COMPANIES]
    reading = [
        PreviewCompany(domain=domain, name=name)
        for domain, name in reversed(state.being_checked.items())
    ]
    return [*state.sorted_early, *reading][:MAX_COMPANIES]


def preview_of(state: RefreshState) -> IndustryPreview:
    counts = state.counts
    return IndustryPreview(
        companies=_companies(state),
        parts=[
            PreviewPart(slug=p.slug, name=p.name, companies=p.companies)
            for p in (counts.by_sub_industry if counts else [])
            if p.companies
        ],
        events=state.events[:MAX_OF_EACH],
        people=state.people[:MAX_OF_EACH],
        problems=[
            PreviewProblem(
                slug=p.slug, title=p.title, summary=p.summary, company_count=len(p.domains)
            )
            for p in state.problems
            if p.kind != "unknown"
        ][:MAX_OF_EACH],
        communities=[
            Community(name=c.name, url=c.url, why_join=c.why_join)
            for c in state.industry.communities
        ][:MAX_OF_EACH],
    )


def key(slug: str) -> str:
    return f"industry_explore:preview:{slug}"


async def write(redis: Any, slug: str, preview: IndustryPreview) -> None:
    try:
        await redis.set(key(slug), preview.model_dump_json(), ex=TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 - a preview never stops a build
        logger.warning(
            "industry_preview.write_failed",
            extra={"extra_fields": {"industry": slug, **exception_fields(exc)}},
        )


async def read(redis: Any, slug: str) -> IndustryPreview | None:
    try:
        raw = await redis.get(key(slug))
    except Exception:  # noqa: BLE001 - the page then shows the progress alone
        return None
    if not raw:
        return None
    try:
        return IndustryPreview.model_validate_json(raw)
    except ValidationError:
        return None


async def clear(redis: Any, slug: str) -> None:
    try:
        await redis.delete(key(slug))
    except Exception:  # noqa: BLE001 - it runs out by itself
        return
