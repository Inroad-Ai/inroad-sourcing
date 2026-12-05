"""Weekly SBIR/STTR intake: one search per tech keyword, then store the
recent Phase I and II awardees as register leads. Each lead already has its
website, so register processing does not have to search for it. Requests are
capped and spaced out; there is no API key."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta

from app.discovery import sbir
from app.domain.budget import JobBoardBudget, JobBoardBudgetExceededError
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

WINDOW_DAYS = 90
MAX_PAGES = 3  # per keyword and year; results arrive newest first


def to_entry(award: sbir.SbirAward, keyword: str) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.SBIR,
        external_id=award.award_id,
        company_name=award.firm,
        country="US",
        region=award.state,
        industry_hint=keyword,
        raw_data={
            "agency": award.agency,
            "phase": award.phase,
            "amount": award.amount,
            "title": award.title,
            "pi_name": award.pi_name,
            "abstract": award.abstract,
            "employee_count": award.employees,
            "company_url": award.company_url,
            "award_year": award.award_year,
        },
        domain=award.domain,
    )


def _recent(award: sbir.SbirAward, start: date) -> bool:
    if award.award_date is not None:
        return award.award_date >= start
    return award.award_year is None or award.award_year >= start.year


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
    for keyword in sbir.TECH_KEYWORDS:
        for year in range(end.year, start.year - 1, -1):
            for page in range(MAX_PAGES):
                if requests:
                    await sleep(REQUEST_DELAY_SECONDS)
                requests += 1
                try:
                    response = await fetcher.fetch(
                        sbir.build_url(keyword, year, page * sbir.PAGE_ROWS),
                        budget=budget,
                        allowed_hosts=frozenset({sbir.SBIR_HOST}),
                        accept_content_types=("application/json",),
                    )
                    awards = sbir.parse_awards(response.body)
                except (FetchError, sbir.SbirParseError) as exc:
                    failed += 1
                    logger.warning(
                        "sbir_intake.query_failed",
                        extra={"extra_fields": {"kind": type(exc).__name__}},
                    )
                    break
                except JobBoardBudgetExceededError:
                    # Out of requests: keep what was found and stop.
                    requests -= 1
                    failed += 1
                    return await _finish(found, store, requests, failed)
                for award in awards:
                    if _recent(award, start):
                        found.setdefault(award.award_id, to_entry(award, keyword))
                # Newest first: a stale award or a short page ends this keyword's year.
                if len(awards) < sbir.PAGE_ROWS or not all(_recent(a, start) for a in awards):
                    break
    return await _finish(found, store, requests, failed)


async def _finish(
    found: dict[str, RegisterEntry], store: Store, requests: int, failed: int
) -> IntakeOutcome:
    stored = await store(list(found.values())) if found else 0
    return IntakeOutcome(requests=requests, failed=failed, found=len(found), stored=stored)
