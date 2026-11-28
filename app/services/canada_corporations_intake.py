"""Monthly Canada intake: reads the federal active-corporations CSV whole
(one request) and stores the ones whose name looks like tech as leads.
The file is large (about 100 MB), so the caller raises the byte caps."""

from __future__ import annotations

import logging

from app.discovery import canada_corporations
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource, looks_like_tech
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import IntakeOutcome, Store

logger = logging.getLogger(__name__)


def to_entry(corp: canada_corporations.CanadaCorporation) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.CANADA_CORPORATIONS,
        external_id=corp.corporation_number,
        company_name=corp.corporation_name,
        country="CA",
        region=corp.jurisdiction,
        industry_hint=None,
        raw_data={"status": corp.status},
    )


async def run(*, fetcher: SafeFetcher, policy: JobBoardPolicy, store: Store) -> IntakeOutcome:
    try:
        response = await fetcher.fetch(
            canada_corporations.ACTIVE_CBCA_URL,
            budget=JobBoardBudget(policy),
            allowed_hosts=frozenset({canada_corporations.ISED_HOST}),
        )
        corporations = canada_corporations.parse_corporations(response.body, looks_like_tech)
    except (FetchError, canada_corporations.CanadaParseError) as exc:
        logger.warning(
            "canada_corporations_intake.failed",
            extra={"extra_fields": {"kind": type(exc).__name__}},
        )
        return IntakeOutcome(requests=1, failed=1)
    if not response.is_success:
        return IntakeOutcome(requests=1, failed=1)
    entries = [to_entry(c) for c in corporations]
    stored = await store(entries) if entries else 0
    return IntakeOutcome(requests=1, found=len(entries), stored=stored)
