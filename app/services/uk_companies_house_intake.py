"""Monthly UK Companies House intake: pages through active companies with
a software SIC code, incorporated in the last year, and stores them as
register leads. The caller's fetcher carries the Basic-auth header."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta

from app.discovery import uk_companies_house as ch
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES_PER_CODE = 5
LOOKBACK_DAYS = 365


def to_entry(company: ch.ChCompany, sic_code: str) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.UK_COMPANIES_HOUSE,
        external_id=company.company_number,
        company_name=company.company_name,
        country="GB",
        region=None,
        industry_hint=sic_code,
        raw_data={"sic_codes": list(company.sic_codes), "address": company.address_snippet},
    )


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    today: date | None = None,
    sleep: Sleep = asyncio.sleep,
) -> IntakeOutcome:
    since = (today or date.today()) - timedelta(days=LOOKBACK_DAYS)
    budget = JobBoardBudget(policy)
    found: dict[str, RegisterEntry] = {}
    requests = failed = 0
    for code in ch.TECH_SIC_CODES:
        for page in range(MAX_PAGES_PER_CODE):
            if requests:
                await sleep(REQUEST_DELAY_SECONDS)
            requests += 1
            try:
                response = await fetcher.fetch(
                    ch.build_search_url(code, PAGE_SIZE, page * PAGE_SIZE, since),
                    budget=budget,
                    allowed_hosts=frozenset({ch.CH_HOST}),
                    accept_content_types=("application/json",),
                )
                companies = ch.parse_search_results(response.body) if response.is_success else None
            except (FetchError, ch.ChParseError) as exc:
                companies = None
                logger.warning(
                    "uk_companies_house_intake.query_failed",
                    extra={"extra_fields": {"kind": type(exc).__name__}},
                )
            if companies is None:
                failed += 1
                break
            for company in companies:
                if ch.is_active(company):
                    found.setdefault(company.company_number, to_entry(company, code))
            if len(companies) < PAGE_SIZE:
                break
    stored = await store(list(found.values())) if found else 0
    return IntakeOutcome(requests=requests, failed=failed, found=len(found), stored=stored)
