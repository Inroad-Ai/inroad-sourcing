"""Thin company-research orchestration. The arq job calls this, never
WebsiteDiscoveryService/WebsiteCrawlService/CompanyExtractionService
directly - keeps the job from needing to know anything about discovery,
crawling, or extraction internals, and gives a future PR (dossier
generation) one seam to add more research steps without touching the job.

Extraction runs directly against crawl_result.documents
(list[CleanDocument]) - no DB round trip. CleanDocument already carries
everything extraction needs (clean_text, page_type, final_url, truncated,
etc - see app/domain/website_crawl.py), so there is no reason to persist
source_documents, close the transaction, reread them, and only then
extract. The job (app/jobs/research_company.py) persists source_documents,
structured_facts, evidence_excerpts, and the run's completion together in
one short transaction, AFTER this method returns - this method itself
never touches Postgres and never holds a session open across the LLM
calls extraction makes.

ATS job ingestion is the one exception to "persist at the end": it is
deterministic and independent of the LLM, so it runs alongside extraction
and hands each finished board scan to a caller-supplied sink that commits it
on its own (see app/jobs/job_scan_sink.py). This module still never touches
Postgres - the sink does - and an extraction failure cannot discard jobs that
were already ingested."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.domain.extraction import (
    DEFAULT_EXTRACTION_POLICY,
    CompanyExtractionResult,
    ExtractionPolicy,
    ExtractorType,
)
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    DescribedJobs,
    JobBoardPolicy,
    JobIngestionResult,
    JobScanSink,
    NormalizedJob,
)
from app.domain.llm import LLMCallBudget, StructuredLLMProvider
from app.domain.website_crawl import (
    DEFAULT_CRAWL_POLICY,
    CleanDocument,
    CrawlPolicy,
    WebsiteCrawlResult,
)
from app.domain.website_discovery import (
    DEFAULT_POLICY,
    DiscoveryPolicy,
    PageType,
    WebsiteDiscoveryResult,
)
from app.services.extraction import CompanyExtractionService
from app.services.job_ingestion import JobIngestionService
from app.services.open_web_discovery import OpenWebReader
from app.services.source_augmentation import SourceAugmentationService
from app.services.website_crawl import WebsiteCrawlService
from app.services.website_discovery import WebsiteDiscoveryService


@dataclass(frozen=True)
class CompanyResearchResult:
    """Transient return value of one research run - not persisted
    directly; app/jobs/research_company.py decides how to map each part to
    storage."""

    discovery: WebsiteDiscoveryResult
    crawl: WebsiteCrawlResult
    extraction: CompanyExtractionResult
    # None when job ingestion is disabled.
    jobs: JobIngestionResult | None = None
    # Openings read off the company's own careers page, when its site links
    # no job board (app/services/open_web_discovery.py's reader).
    careers_openings: list[NormalizedJob] = field(default_factory=list)


def careers_page(documents: list[CleanDocument]) -> CleanDocument | None:
    """The page most likely to list openings: a jobs page before a careers
    page, the longest of each."""
    for page_type in (PageType.JOBS, PageType.CAREERS):
        pages = [d for d in documents if d.page_type is page_type and d.clean_text.strip()]
        if pages:
            return max(pages, key=lambda d: len(d.clean_text))
    return None


ProgressReporter = Callable[[dict[str, Any]], Awaitable[None]]


class CompanyResearchService:
    # Job ingestion is optional: without a sink the stage is skipped. Class
    # level defaults so the service is valid whether or not it was given one.
    _job_sink: JobScanSink | None = None
    # Olostep gap-filling is optional too: without it the crawl's documents
    # go to extraction as they are.
    _augmentation: SourceAugmentationService | None = None
    # Reads a careers page when the site links no job board; optional like
    # the two above, so a service built without it skips the step.
    _careers: OpenWebReader | None = None
    # Told each step as it starts and finishes, for live display; optional.
    _report: ProgressReporter | None = None
    # Set as soon as job ingestion finishes - including when a later stage
    # raises - so the caller can still report what was ingested.
    jobs_result: JobIngestionResult | None = None

    def __init__(
        self,
        *,
        provider: StructuredLLMProvider,
        research_run_id: uuid.UUID,
        discovery_policy: DiscoveryPolicy = DEFAULT_POLICY,
        crawl_policy: CrawlPolicy = DEFAULT_CRAWL_POLICY,
        extraction_policy: ExtractionPolicy = DEFAULT_EXTRACTION_POLICY,
        job_sink: JobScanSink | None = None,
        job_policy: JobBoardPolicy = DEFAULT_JOB_BOARD_POLICY,
        described_jobs: DescribedJobs | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        augmentation: SourceAugmentationService | None = None,
        llm_budget: LLMCallBudget | None = None,
        on_progress: ProgressReporter | None = None,
    ) -> None:
        self._discovery = WebsiteDiscoveryService(policy=discovery_policy, transport=transport)
        self._crawl = WebsiteCrawlService(policy=crawl_policy, transport=transport)
        self._extraction = CompanyExtractionService(
            provider=provider,
            research_run_id=research_run_id,
            policy=extraction_policy,
            call_budget=llm_budget,
        )
        self._jobs = JobIngestionService(
            policy=job_policy, transport=transport, described=described_jobs
        )
        self._careers = OpenWebReader(provider)
        self._report = on_progress
        self._progress: dict[str, Any] = {}
        self._job_sink = job_sink
        self._augmentation = augmentation

    async def run(
        self, domain: str, *, skip_extractors: frozenset[ExtractorType] = frozenset()
    ) -> CompanyResearchResult:
        await self._step("site", "running")
        discovery_result = await self._discovery.discover(domain)
        crawl_result = await self._crawl.crawl(discovery_result)
        if self._augmentation is not None:
            # Fills gaps the crawl left (thin official pages, missing
            # categories) before extraction sees the documents.
            crawl_result = await self._augmentation.augment(discovery_result, crawl_result)

        # Job ingestion is deterministic and independent of the LLM, so it
        # runs alongside extraction and persists through its own sink; an
        # extraction failure must not take already-ingested jobs with it.
        # The task never raises, so awaiting it in `finally` is safe and
        # guarantees it has finished before any extraction error escapes.
        await self._step("site", "done", len(crawl_result.documents))
        await self._step("jobs", "running")
        await self._step("facts", "running")
        jobs_task = self._start_job_ingestion(crawl_result)
        careers_task = asyncio.create_task(self._careers_openings(crawl_result))
        try:
            extraction_result = await self._extraction.extract(
                crawl_result.documents, skip=skip_extractors
            )
            await self._step("facts", "done", len(extraction_result.facts))
            careers_openings = await careers_task
        except asyncio.CancelledError:
            careers_task.cancel()
            if jobs_task is not None:
                jobs_task.cancel()
            raise
        finally:
            if jobs_task is not None and not jobs_task.cancelled():
                self.jobs_result = await jobs_task

        board_jobs = sum(
            b.jobs_normalized for b in (self.jobs_result.boards if self.jobs_result else [])
        )
        await self._step("jobs", "done", board_jobs + len(careers_openings))
        return CompanyResearchResult(
            discovery=discovery_result,
            crawl=crawl_result,
            extraction=extraction_result,
            jobs=self.jobs_result,
            careers_openings=careers_openings,
        )

    async def _step(self, step: str, status: str, count: int | None = None) -> None:
        """Best effort: a progress write that fails costs the display, never
        the research."""
        if self._report is None:
            return
        self._progress[step] = {"status": status, **({"count": count} if count is not None else {})}
        with contextlib.suppress(Exception):
            await self._report(dict(self._progress))

    async def _careers_openings(self, crawl_result: WebsiteCrawlResult) -> list[NormalizedJob]:
        """Only for a site that links no job board: a board is the better
        source, and reading the page costs a model call. Never raises."""
        if self._careers is None or crawl_result.board_references:
            return []
        page = careers_page(crawl_result.documents)
        if page is None:
            return []
        return await self._careers.postings_from_careers_page(
            page.clean_text, page_url=page.final_url, roles=None
        )

    def _start_job_ingestion(
        self, crawl_result: WebsiteCrawlResult
    ) -> asyncio.Task[JobIngestionResult] | None:
        if self._job_sink is None:
            return None
        return asyncio.create_task(self._jobs.run(crawl_result.board_references, self._job_sink))
