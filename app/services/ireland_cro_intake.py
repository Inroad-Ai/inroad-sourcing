"""Monthly Ireland CRO intake: pages through the open-data company search
for a few tech words and stores the active companies as register leads."""

from __future__ import annotations

import asyncio
import logging

from app.discovery import ireland_cro
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES_PER_QUERY = 5


def to_entry(company: ireland_cro.CroCompany, query: str) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.IRELAND_CRO,
        external_id=company.company_number,
        company_name=company.company_name,
        country="IE",
        region=None,
        industry_hint=query,
        raw_data={"type": company.type, "address": company.address},
    )


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    sleep: Sleep = asyncio.sleep,
) -> IntakeOutcome:
    budget = JobBoardBudget(policy)
    found: dict[str, RegisterEntry] = {}
    requests = failed = 0
    for query in ireland_cro.TECH_QUERIES:
        for page in range(MAX_PAGES_PER_QUERY):
            if requests:
                await sleep(REQUEST_DELAY_SECONDS)
            requests += 1
            try:
                response = await fetcher.fetch(
                    ireland_cro.build_search_url(query, PAGE_SIZE, page * PAGE_SIZE),
                    budget=budget,
                    allowed_hosts=frozenset({ireland_cro.CRO_HOST}),
                    accept_content_types=("application/json",),
                )
                companies = ireland_cro.parse_company_list(response.body)
            except (FetchError, ireland_cro.CroParseError) as exc:
                failed += 1
                logger.warning(
                    "ireland_cro_intake.query_failed",
                    extra={"extra_fields": {"kind": type(exc).__name__}},
                )
                break
            for company in companies:
                if ireland_cro.is_active(company):
                    found.setdefault(company.company_number, to_entry(company, query))
            if len(companies) < PAGE_SIZE:
                break
    stored = await store(list(found.values())) if found else 0
    return IntakeOutcome(requests=requests, failed=failed, found=len(found), stored=stored)
