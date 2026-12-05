"""Weekly Y Combinator directory intake. The Algolia key is read from the
/companies page each run (it expires within a day), then companies are read one
batch at a time because Algolia returns at most 1,000 hits per query.

A full sync reads every batch; an incremental run reads only the newest few.
Only Active companies are kept. Leads without a website are kept too, with no
domain, so register processing can look for one. Requests are capped and
spaced out."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.discovery import yc_directory as yc
from app.domain.budget import JobBoardBudget, JobBoardBudgetExceededError
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource, company_host
from app.net.fetcher import FetchedResponse, FetchError, SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

INCREMENTAL_BATCHES = 4  # includes announced future batches, which hold few companies
MIN_FULL_SYNC_TOTAL = 100  # fewer than this means the index moved, not that YC shrank
RATE_LIMIT_DELAYS = (2.0, 4.0, 8.0)
MAX_LONG_DESCRIPTION = 2000
NOT_A_COUNTRY = frozenset(
    {"Remote", "Partly Remote", "Fully Remote", "America / Canada", "Unspecified", "Europe"}
)
Refresh = Callable[[list[RegisterEntry]], Awaitable[int]]


def country_of(regions: list[str]) -> str:
    if "United States of America" in regions:
        return "US"
    return next((r for r in regions if r not in NOT_A_COUNTRY), "unknown")


def to_entry(company: yc.YcCompany) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.YC,
        external_id=company.slug,
        company_name=company.name,
        country=country_of(company.regions),
        industry_hint=company.industry,
        raw_data={
            "batch": company.batch,
            "status": company.status,
            "is_hiring": company.is_hiring,
            "team_size": company.team_size,
            "industries": company.industries,
            "regions": company.regions,
            "tags": company.tags,
            "one_liner": company.one_liner,
            "long_description": (company.long_description or "")[:MAX_LONG_DESCRIPTION] or None,
            "launched_at": company.launched_at,
            "location": company.location,
        },
        domain=company_host(company.website) if company.website else None,
    )


class _Reader:
    def __init__(self, fetcher: SafeFetcher, budget: JobBoardBudget, sleep: Sleep) -> None:
        self._fetcher, self._budget, self._sleep = fetcher, budget, sleep
        self.requests = 0

    async def get(
        self, url: str, host: str, content_type: str, *, retry_rate_limit: bool
    ) -> FetchedResponse:
        """Retries only a 429, with growing pauses; every attempt is counted."""
        delays = iter(RATE_LIMIT_DELAYS if retry_rate_limit else ())
        while True:
            self.requests += 1
            try:
                response = await self._fetcher.fetch(
                    url,
                    budget=self._budget,
                    allowed_hosts=frozenset({host}),
                    accept_content_types=(content_type,),
                )
            except JobBoardBudgetExceededError:
                self.requests -= 1
                raise
            delay = next(delays, None)
            if response.status_code == 429 and delay is not None:
                logger.warning("yc_intake.rate_limited")
                await self._sleep(delay)
                continue
            return response


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    refresh: Refresh,
    full_sync: bool,
    sleep: Sleep = asyncio.sleep,
) -> IntakeOutcome:
    reader = _Reader(fetcher, JobBoardBudget(policy), sleep)
    try:
        page = await reader.get(yc.COMPANIES_URL, yc.YC_HOST, "text/html", retry_rate_limit=False)
        if not page.is_success:
            raise yc.YcParseError
        creds = yc.parse_credentials(page.body)
        await sleep(REQUEST_DELAY_SECONDS)
        facets = await reader.get(
            yc.facets_url(creds), creds.host, "application/json", retry_rate_limit=True
        )
        if facets.status_code in (401, 403):
            logger.error("yc_intake.auth_failed")
            return IntakeOutcome(requests=reader.requests, failed=1)
        if not facets.is_success:
            raise yc.YcParseError
        batches = yc.parse_facets(facets.body)
    except (FetchError, yc.YcParseError, JobBoardBudgetExceededError) as exc:
        logger.warning(
            "yc_intake.setup_failed", extra={"extra_fields": {"kind": type(exc).__name__}}
        )
        return IntakeOutcome(requests=reader.requests, failed=1)

    if full_sync and sum(batches.values()) < MIN_FULL_SYNC_TOTAL:
        logger.error("yc_intake.index_empty")
        return IntakeOutcome(requests=reader.requests, failed=1)
    names = yc.newest_batches(list(batches), len(batches) if full_sync else INCREMENTAL_BATCHES)

    found: dict[str, RegisterEntry] = {}
    failed = 0
    for batch in names:
        await sleep(REQUEST_DELAY_SECONDS)
        try:
            response = await reader.get(
                yc.batch_url(creds, batch), creds.host, "application/json", retry_rate_limit=True
            )
            if not response.is_success:
                raise yc.YcParseError
            companies, total = yc.parse_hits(response.body)
        except JobBoardBudgetExceededError:
            failed += 1
            break
        except (FetchError, yc.YcParseError) as exc:
            failed += 1
            logger.warning(
                "yc_intake.page_failed", extra={"extra_fields": {"kind": type(exc).__name__}}
            )
            continue
        if total > len(companies):
            failed += 1
            logger.warning("yc_intake.batch_truncated")
        for company in companies:
            if company.status == "Active":
                found.setdefault(company.slug, to_entry(company))

    entries = list(found.values())
    stored = await store(entries) if entries else 0
    if entries:
        await refresh(entries)
    return IntakeOutcome(requests=reader.requests, failed=failed, found=len(entries), stored=stored)
