"""Monthly NL IND intake: reads the recognised-sponsor register page (one
request) and stores every sponsor as a lead, keyed by KVK number."""

from __future__ import annotations

import logging

from app.discovery import nl_ind_register
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import IntakeOutcome, Store

logger = logging.getLogger(__name__)


def to_entry(sponsor: nl_ind_register.IndSponsor) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.NL_IND,
        external_id=sponsor.kvk_number,
        company_name=sponsor.name,
        country="NL",
        raw_data={"category": sponsor.category},
    )


async def run(*, fetcher: SafeFetcher, policy: JobBoardPolicy, store: Store) -> IntakeOutcome:
    try:
        response = await fetcher.fetch(
            nl_ind_register.WORK_REGISTER_URL,
            budget=JobBoardBudget(policy),
            allowed_hosts=frozenset({nl_ind_register.IND_HOST}),
        )
        if not response.is_success:
            return IntakeOutcome(requests=1, failed=1)
        sponsors = nl_ind_register.parse_sponsor_list(response.body.decode("utf-8", "replace"))
    except (FetchError, nl_ind_register.IndParseError) as exc:
        logger.warning("nl_ind_intake.failed", extra={"extra_fields": {"kind": type(exc).__name__}})
        return IntakeOutcome(requests=1, failed=1)
    entries = [to_entry(s) for s in sponsors]
    stored = await store(entries) if entries else 0
    return IntakeOutcome(requests=1, found=len(entries), stored=stored)
