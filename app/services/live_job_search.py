"""Searches the free live job sources (app/discovery/live_jobs.py) for one
discovery run. Every candidate comes back proven: its posting was read just
now from where the employer publishes it, beside the employer's own website.

Never raises: a source that is slow, down or changed only adds nothing."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

from app.core.logging import exception_fields
from app.discovery import live_jobs
from app.discovery.live_jobs import LiveJob
from app.domain.budget import JobBoardBudget, JobBoardBudgetExceededError
from app.domain.company_discovery import (
    Candidate,
    CandidateSource,
    DiscoveryRequest,
    HitEvidence,
    Resolution,
)
from app.domain.job_board import JobBoardPolicy
from app.net.fetcher import FetchError, SafeFetcher

logger = logging.getLogger(__name__)

ORIGIN = "live_jobs"
MAX_COMPANIES = 20
MAX_NHS_EMPLOYERS = 10
MAX_NHS_ADVERTS = 40
MAX_JOBS_PER_COMPANY = 9
_CONCURRENCY = 4
_JSON = ("application/json",)
_HOSTS = frozenset({live_jobs.WORKABLE_HOST, live_jobs.NHS_HOST, live_jobs.NHS_ADVERT_HOST})
_HTML = ("text/html", "application/xhtml+xml")

LiveSearch = Callable[[DiscoveryRequest], Awaitable[list[Candidate]]]


class LiveJobSearch:
    def __init__(
        self, fetcher: SafeFetcher, policy: JobBoardPolicy, *, timeout_seconds: float = 25.0
    ) -> None:
        self._fetcher = fetcher
        self._policy = policy
        self._timeout = timeout_seconds

    async def search(self, request: DiscoveryRequest) -> list[Candidate]:
        budget = JobBoardBudget(self._policy)
        found = await asyncio.gather(
            self._source("workable", self._workable(request, budget)),
            self._source("nhs", self._nhs(request, budget)),
        )
        jobs = live_jobs.closest((f for part in found for f in part), request)
        return _by_company(jobs)

    async def _source(self, name: str, work: Awaitable[list[LiveJob]]) -> list[LiveJob]:
        try:
            return await asyncio.wait_for(work, timeout=self._timeout)
        except Exception as exc:  # noqa: BLE001 - extra jobs only; the run stands
            logger.warning(
                "live_jobs.source_failed",
                extra={"extra_fields": {"source": name, **exception_fields(exc)}},
            )
            return []

    async def _workable(self, request: DiscoveryRequest, budget: JobBoardBudget) -> list[LiveJob]:
        urls = live_jobs.workable_urls(request)
        bodies = await self._read_all(urls, budget, accept=_JSON)
        more = [
            following
            for url, body in zip(urls, bodies, strict=True)
            if body and (following := live_jobs.workable_next_page(url, body))
        ]
        bodies += await self._read_all(
            more[: live_jobs.MAX_WORKABLE_SECOND_PAGES], budget, accept=_JSON
        )
        return [job for body in bodies if body for job in live_jobs.parse_workable(body)]

    async def _nhs(self, request: DiscoveryRequest, budget: JobBoardBudget) -> list[LiveJob]:
        """The listing names employers only: the closest advert of each one is
        read for its website and full text, and gives the site to the rest.
        Someone who needs a visa has every advert read instead: only the text
        says whether that post is sponsored."""
        bodies = await self._read_all(live_jobs.nhs_urls(request), budget)
        listed = [job for body in bodies if body for job in live_jobs.parse_nhs(body)]
        by_employer: dict[str, list[LiveJob]] = {}
        ranked = live_jobs.closest(listed, request)
        if request.relocation:
            ranked = ranked[:MAX_NHS_ADVERTS]
            pages = await self._read_all([j.job.source_url for j in ranked], budget, accept=_HTML)
            return [
                read
                for job, page in zip(ranked, pages, strict=True)
                if page and (read := live_jobs.with_nhs_advert(job, _decoded(page)))
            ]
        for job in ranked:
            by_employer.setdefault(job.company, []).append(job)
        groups = list(by_employer.values())[:MAX_NHS_EMPLOYERS]
        pages = await self._read_all(
            [group[0].job.source_url for group in groups], budget, accept=_HTML
        )
        found: list[LiveJob] = []
        for group, page in zip(groups, pages, strict=True):
            first = live_jobs.with_nhs_advert(group[0], _decoded(page)) if page else None
            if first is not None:
                found.append(first)
                found += [replace(job, domain=first.domain) for job in group[1:]]
        return found

    async def _read_all(
        self, urls: Sequence[str], budget: JobBoardBudget, *, accept: tuple[str, ...] | None = None
    ) -> list[bytes | None]:
        """Same order as `urls`; None for one that could not be read."""
        limit = asyncio.Semaphore(_CONCURRENCY)

        async def read(url: str) -> bytes | None:
            async with limit:
                try:
                    response = await self._fetcher.fetch(
                        url, budget=budget, accept_content_types=accept, allowed_hosts=_HOSTS
                    )
                except (FetchError, JobBoardBudgetExceededError):
                    return None
            return response.body if response.is_success else None

        return list(await asyncio.gather(*(read(url) for url in urls)))


def _decoded(page: bytes) -> str:
    return page.decode("utf-8", errors="replace")


def _by_company(jobs: Sequence[LiveJob]) -> list[Candidate]:
    """One candidate per employer, in the order of its closest job."""
    groups: dict[str, list[LiveJob]] = {}
    for found in jobs:
        if found.domain:
            groups.setdefault(found.domain, []).append(found)
    return [_candidate(domain, group) for domain, group in list(groups.items())[:MAX_COMPANIES]]


def _candidate(domain: str, group: list[LiveJob]) -> Candidate:
    postings = [found.job for found in group[:MAX_JOBS_PER_COMPANY]]
    first = postings[0]
    return Candidate(
        source=CandidateSource.LIVE_JOBS,
        company_name=group[0].company,
        domain=domain,
        # The employer's own account or advert names the site.
        resolution=Resolution.BOARD_SITE_LINK,
        proof_url=first.source_url,
        posting=first,
        alternatives=postings[1:],
        role_titles=[first.title],
        evidence=[
            HitEvidence(url=first.source_url, title=first.title, snippet=None, query_index=0)
        ],
        origin=ORIGIN,
        verified_via="ats_proof",
    )
