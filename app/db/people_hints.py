"""Candidate-URL hints for a people collection (PR #8 Stage 3). Read-only.
Only URLs leave here, and the provider revalidates every one against the
run's current site and robots.txt (app/people/scope.py); nothing else in a
stored record - its root, classification, status or robots result - is
trusted. Kept parallel to the signal provider's reader (D7)."""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.discovery_result import from_dict
from app.db.transaction_limits import positive_interval
from app.models.people_page import PeoplePage
from app.models.research_run import ResearchRun
from app.people.scope import PeopleSiteHints

logger = logging.getLogger(__name__)

MAX_REGISTRY_URLS = 20


async def load_hints(
    db: AsyncSession, *, domain: str, max_discovery_age: timedelta
) -> PeopleSiteHints:
    registry = await db.scalars(
        select(PeoplePage.normalized_url)
        .where(PeoplePage.domain == domain)
        .order_by(PeoplePage.last_observed_at.desc(), PeoplePage.normalized_url)
        .limit(MAX_REGISTRY_URLS)
    )
    payload = await db.scalar(
        select(ResearchRun.discovery_result)
        .where(
            ResearchRun.domain == domain,
            ResearchRun.status == "completed",
            ResearchRun.discovery_result.is_not(None),
            ResearchRun.completed_at
            >= func.clock_timestamp() - positive_interval(max_discovery_age),
        )
        .order_by(ResearchRun.completed_at.desc())
        .limit(1)
    )
    root: str | None = None
    urls: tuple[str, ...] = ()
    if payload is not None:
        try:
            discovery = from_dict(payload)
        except (ValueError, KeyError, TypeError):
            # Another schema version or a malformed payload: not trusted.
            logger.warning("people.stored_discovery_unusable")
        else:
            root = discovery.root_url
            urls = tuple(page.url for page in discovery.pages)
    return PeopleSiteHints(registry_urls=tuple(registry), stored_root_url=root, stored_urls=urls)
