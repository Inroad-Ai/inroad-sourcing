"""Runs one free open-data source (an OpenSource spec from
app/discovery/open_sources/) end to end: request its pages through SafeFetcher
pinned to the source's one host, parse each body, drop repeats, and store the
new leads once.

Paging: pages of one query run in order; a page with fewer raw rows than its
page_size, a non-2xx answer, a fetch error or a parse error ends that query
(the rest of the source still runs). Nothing here raises: every failure is
counted in the outcome and logged without its message, and the next
scheduled run tries again."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date

from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.open_sources import OpenSource, OpenSourceParseError
from app.domain.register_discovery import RegisterEntry
from app.net.fetcher import SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome, Sleep, Store

# Counts one request against the source's quotas; False means a quota is used up.
Spend = Callable[[], Awaitable[bool]]

logger = logging.getLogger(__name__)


async def run(
    spec: OpenSource,
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    today: date | None = None,
    sleep: Sleep = asyncio.sleep,
    spend: Spend | None = None,
) -> IntakeOutcome:
    today = today or date.today()
    budget = JobBoardBudget(policy)
    found: dict[str, RegisterEntry] = {}
    finished_queries: set[str] = set()
    requests = failed = 0
    quota_exhausted = False
    gap = max(REQUEST_DELAY_SECONDS, spec.min_interval_seconds)
    for page in spec.pages(today):
        # Only a named query is paged; unnamed pages are independent requests.
        if page.query and page.query in finished_queries:
            continue
        if spend is not None and not await spend():
            quota_exhausted = True
            logger.info(
                "open_source_intake.quota_exhausted",
                extra={"extra_fields": {"source": spec.source}},
            )
            break
        if requests:
            await sleep(gap)
        requests += 1
        try:
            response = await fetcher.fetch(
                page.url,
                budget=budget,
                allowed_hosts=frozenset({spec.host}),
                json_body=page.json_body,
            )
            if not response.is_success:
                raise OpenSourceParseError(f"status {response.status_code}")
            parsed = spec.parse(response.body, today)
        # A dropped connection can surface as a transport error SafeFetcher does
        # not wrap; one bad page must never stop the run.
        except Exception as exc:  # noqa: BLE001
            failed += 1
            finished_queries.add(page.query)
            logger.warning(
                "open_source_intake.page_failed",
                extra={"extra_fields": {"source": spec.source, "kind": type(exc).__name__}},
            )
            continue
        for entry in parsed.entries:
            found.setdefault(entry.external_id, entry)
        if page.page_size is None or parsed.raw_rows < page.page_size:
            finished_queries.add(page.query)
    stored = await store(list(found.values())) if found else 0
    return IntakeOutcome(
        requests=requests,
        failed=failed,
        found=len(found),
        stored=stored,
        quota_exhausted=quota_exhausted,
    )
