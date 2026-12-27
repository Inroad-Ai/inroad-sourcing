"""Searches the free live job sources (app/discovery/live_jobs.py) for one
discovery run. A Workable or NHS candidate comes back proven: its posting was
read just now from where the employer publishes it, beside the employer's own
website. A Himalayas one comes back with the employer's board that carries the
same job, for CandidateProof to show whose board it is.

Never raises: a source that is slow, down or changed only adds nothing."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import TypeVar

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
from app.domain.job_board import BoardRef, JobBoardPolicy, NormalizedJob
from app.net.fetcher import FetchError, SafeFetcher
from app.services.employer_boards import EmployerBoards, TextCache, cached, remember
from app.utils.countries import country_code

logger = logging.getLogger(__name__)

ORIGIN = "live_jobs"
MAX_COMPANIES = 20
MAX_NHS_EMPLOYERS = 10
MAX_NHS_ADVERTS = 40
MAX_JOBS_PER_COMPANY = 9
MAX_HIMALAYAS_EMPLOYERS = 24
_EMPLOYERS_AT_ONCE = 8
# Workable refuses too many searches from one address (429), and Himalayas'
# terms ask for its answers to be cached.
_ANSWER_TTL_SECONDS = 3600
# Employers still being checked by then are left out of this run.
_HIMALAYAS_SECONDS = 12.0
_CONCURRENCY = 4
_JSON = ("application/json",)
_HOSTS = frozenset(
    {
        live_jobs.WORKABLE_HOST,
        live_jobs.NHS_HOST,
        live_jobs.NHS_ADVERT_HOST,
        live_jobs.HIMALAYAS_HOST,
    }
)
_HTML = ("text/html", "application/xhtml+xml")

T = TypeVar("T")
LiveSearch = Callable[[DiscoveryRequest], Awaitable[list[Candidate]]]


class LiveJobSearch:
    def __init__(
        self,
        fetcher: SafeFetcher,
        policy: JobBoardPolicy,
        *,
        boards: EmployerBoards | None = None,
        cache: TextCache | None = None,
        timeout_seconds: float = 25.0,
    ) -> None:
        """Without `boards`, Himalayas is not asked."""
        self._fetcher = fetcher
        self._policy = policy
        self._boards = boards
        self._cache = cache
        self._timeout = timeout_seconds

    async def search(self, request: DiscoveryRequest) -> list[Candidate]:
        budget = JobBoardBudget(self._policy)
        workable, nhs, listed = await asyncio.gather(
            self._source("workable", self._workable(request, budget)),
            self._source("nhs", self._nhs(request, budget)),
            self._source("himalayas", self._himalayas(request, budget)),
        )
        return _by_company(live_jobs.closest([*workable, *nhs], request)) + listed

    async def _source(self, name: str, work: Awaitable[list[T]]) -> list[T]:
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
        bodies = await self._read_kept(urls, budget)
        more = [
            following
            for url, body in zip(urls, bodies, strict=True)
            if body and (following := live_jobs.workable_next_page(url, body))
        ]
        bodies += await self._read_kept(more[: live_jobs.MAX_WORKABLE_SECOND_PAGES], budget)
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

    async def _himalayas(
        self, request: DiscoveryRequest, budget: JobBoardBudget
    ) -> list[Candidate]:
        boards = self._boards
        if boards is None:
            return []
        home = country_code(request.locations[-1]) if request.locations else None
        bodies = await self._read_kept(live_jobs.himalayas_urls(request), budget)
        found = [j for body in bodies if body for j in live_jobs.parse_himalayas(body, home=home)]
        employers: dict[str, list[LiveJob]] = {}
        for job in live_jobs.closest(found, request):
            employers.setdefault(job.slug or "", []).append(job)
        limit = asyncio.Semaphore(_EMPLOYERS_AT_ONCE)

        async def check(slug: str, group: list[LiveJob]) -> Candidate | None:
            listings = [found.job for found in group]
            async with limit:
                ref = await boards.find(group[0].company, slug, listings)
            return _listed_candidate(group[0].company, ref, listings) if ref else None

        checks = [
            asyncio.ensure_future(check(slug, group))
            for slug, group in list(employers.items())[:MAX_HIMALAYAS_EMPLOYERS]
        ]
        if not checks:
            return []
        try:
            await asyncio.wait(checks, timeout=_HIMALAYAS_SECONDS)
        finally:
            late = [check for check in checks if not check.done()]
            for task in late:
                task.cancel()
        if late:
            logger.info(
                "live_jobs.employers_not_checked", extra={"extra_fields": {"count": len(late)}}
            )
        # In the order of the closest job. One failed check costs one employer.
        done = (c for c in checks if c.done() and not c.cancelled() and c.exception() is None)
        return [candidate for c in done if (candidate := c.result()) is not None]

    async def _read_kept(self, urls: Sequence[str], budget: JobBoardBudget) -> list[bytes | None]:
        """Same as _read_all for JSON, each answer kept for an hour."""
        keys = [f"sourcing:live_jobs:{hashlib.sha256(url.encode()).hexdigest()}" for url in urls]
        kept = await asyncio.gather(*(cached(self._cache, key) for key in keys))
        missing = [i for i, body in enumerate(kept) if body is None]
        read = await self._read_all([urls[i] for i in missing], budget, accept=_JSON)
        bodies = [body.encode() if body is not None else None for body in kept]
        for i, body in zip(missing, read, strict=True):
            bodies[i] = body
            if body:
                await remember(self._cache, keys[i], _decoded(body), _ANSWER_TTL_SECONDS)
        return bodies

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


def _listed_candidate(company: str, ref: BoardRef, listings: list[NormalizedJob]) -> Candidate:
    first = listings[0]
    return Candidate(
        source=CandidateSource.ATS_BOARD,
        company_name=company,
        ats_provider=ref.provider.value,
        ats_token=ref.token,
        ats_region=ref.region,
        role_titles=[first.title],
        evidence=[
            HitEvidence(url=first.source_url, title=first.title, snippet=None, query_index=0)
        ],
        origin=ORIGIN,
        listings=listings,
    )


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
