"""Weekly SEC EDGAR Form D intake: one search per tech query, then store
the new filers as register leads. At most one request per query, with a
pause between them; the User-Agent is set by the caller's fetcher."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta

from app.discovery import sec_edgar
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

MAX_REQUESTS = 10
WINDOW_DAYS = 8  # a little over a week, so a late run leaves no gap


def to_entry(filing: sec_edgar.EdgarFiling, query: str) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.SEC_EDGAR,
        external_id=filing.file_number,
        company_name=filing.company_name,
        country="US",
        region=filing.state,
        industry_hint=query,
        raw_data={
            "form": filing.form_type,
            "filed": filing.filed_date,
            "accession": filing.accession,
        },
    )


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    today: date | None = None,
    sleep: Sleep = asyncio.sleep,
) -> IntakeOutcome:
    end = today or date.today()
    start = end - timedelta(days=WINDOW_DAYS)
    budget = JobBoardBudget(policy)
    found: dict[str, RegisterEntry] = {}
    requests = failed = 0
    for query in sec_edgar.TECH_QUERIES[:MAX_REQUESTS]:
        if requests:
            await sleep(REQUEST_DELAY_SECONDS)
        requests += 1
        try:
            response = await fetcher.fetch(
                sec_edgar.build_search_url(query, start, end),
                budget=budget,
                allowed_hosts=frozenset({sec_edgar.EDGAR_HOST}),
                accept_content_types=("application/json",),
            )
            filings = sec_edgar.parse_search_results(response.body)
        except (FetchError, sec_edgar.EdgarParseError) as exc:
            failed += 1
            logger.warning(
                "sec_edgar_intake.query_failed",
                extra={"extra_fields": {"kind": type(exc).__name__}},
            )
            continue
        for filing in filings:
            found.setdefault(filing.file_number, to_entry(filing, query))
    stored = await store(list(found.values())) if found else 0
    return IntakeOutcome(requests=requests, failed=failed, found=len(found), stored=stored)
