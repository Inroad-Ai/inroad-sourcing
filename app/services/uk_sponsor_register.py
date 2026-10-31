"""Refreshes the UK register of licensed sponsors from gov.uk: the
publication page names the day's CSV, which is read and stored whole when
it is newer than the stored one. Two requests, both to fixed gov.uk hosts
through SafeFetcher; gov.uk's robots.txt allows both paths."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date

from app.discovery import uk_sponsor_register as register
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.net.fetcher import SafeFetcher

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RegisterRefresh:
    status: str  # stored | unchanged | unavailable
    register_date: date | None = None
    rows: int = 0


async def refresh(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    stored_date: date | None,
    store: Callable[[list[register.SponsorRow], date | None], Awaitable[None]],
) -> RegisterRefresh:
    budget = JobBoardBudget(policy)
    page = await fetcher.fetch(
        register.PUBLICATION_URL,
        budget=budget,
        allowed_hosts=frozenset({register.PUBLICATION_HOST}),
    )
    found = (
        register.find_csv(page.body.decode("utf-8", errors="replace")) if page.is_success else None
    )
    if found is None:
        logger.warning("uk_sponsor_register.csv_not_found")
        return RegisterRefresh(status="unavailable")
    url, register_date = found
    if stored_date is not None and register_date is not None and register_date <= stored_date:
        return RegisterRefresh(status="unchanged", register_date=stored_date)
    response = await fetcher.fetch(
        url, budget=budget, allowed_hosts=frozenset({register.ASSET_HOST})
    )
    if not response.is_success:
        return RegisterRefresh(status="unavailable")
    rows = register.parse(response.body.decode("utf-8-sig", errors="replace"))
    if not rows:
        return RegisterRefresh(status="unavailable")
    await store(rows, register_date)
    return RegisterRefresh(status="stored", register_date=register_date, rows=len(rows))
