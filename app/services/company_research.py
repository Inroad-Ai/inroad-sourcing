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
import uuid
from dataclasses import dataclass

import httpx

from app.domain.extraction import (
    DEFAULT_EXTRACTION_POLICY,
    CompanyExtractionResult,
    ExtractionPolicy,
)
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    JobBoardPolicy,
    JobIngestionResult,
    JobScanSink,
)
from app.domain.llm import LLMCallBudget, StructuredLLMProvider
from app.domain.website_crawl import DEFAULT_CRAWL_POLICY, CrawlPolicy, WebsiteCrawlResult
from app.domain.website_discovery import DEFAULT_POLICY, DiscoveryPolicy, WebsiteDiscoveryResult
from app.services.extraction import CompanyExtractionService
from app.services.job_ingestion import JobIngestionService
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


class CompanyResearchService:
    # Job ingestion is optional: without a sink the stage is skipped. Class
    # level defaults so the service is valid whether or not it was given one.
    _job_sink: JobScanSink | None = None
    # Olostep gap-filling is optional too: without it the crawl's documents
    # go to extraction as they are.
    _augmentation: SourceAugmentationService | None = None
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
        transport: httpx.AsyncBaseTransport | None = None,
        augmentation: SourceAugmentationService | None = None,
        llm_budget: LLMCallBudget | None = None,
    ) -> None:
        self._discovery = WebsiteDiscoveryService(policy=discovery_policy, transport=transport)
        self._crawl = WebsiteCrawlService(policy=crawl_policy, transport=transport)
        self._extraction = CompanyExtractionService(
            provider=provider,
            research_run_id=research_run_id,
            policy=extraction_policy,
            call_budget=llm_budget,
        )
        self._jobs = JobIngestionService(policy=job_policy, transport=transport)
        self._job_sink = job_sink
        self._augmentation = augmentation

    async def run(self, domain: str) -> CompanyResearchResult:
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
        jobs_task = self._start_job_ingestion(crawl_result)
        try:
            extraction_result = await self._extraction.extract(crawl_result.documents)
        except asyncio.CancelledError:
            if jobs_task is not None:
                jobs_task.cancel()
            raise
        finally:
            if jobs_task is not None and not jobs_task.cancelled():
                self.jobs_result = await jobs_task

        return CompanyResearchResult(
            discovery=discovery_result,
            crawl=crawl_result,
            extraction=extraction_result,
            jobs=self.jobs_result,
        )

    def _start_job_ingestion(
        self, crawl_result: WebsiteCrawlResult
    ) -> asyncio.Task[JobIngestionResult] | None:
        if self._job_sink is None:
            return None
        return asyncio.create_task(self._jobs.run(crawl_result.board_references, self._job_sink))
