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
calls extraction makes."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from app.domain.extraction import (
    DEFAULT_EXTRACTION_POLICY,
    CompanyExtractionResult,
    ExtractionPolicy,
)
from app.domain.llm import StructuredLLMProvider
from app.domain.website_crawl import DEFAULT_CRAWL_POLICY, CrawlPolicy, WebsiteCrawlResult
from app.domain.website_discovery import DEFAULT_POLICY, DiscoveryPolicy, WebsiteDiscoveryResult
from app.services.extraction import CompanyExtractionService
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


class CompanyResearchService:
    def __init__(
        self,
        *,
        provider: StructuredLLMProvider,
        research_run_id: uuid.UUID,
        discovery_policy: DiscoveryPolicy = DEFAULT_POLICY,
        crawl_policy: CrawlPolicy = DEFAULT_CRAWL_POLICY,
        extraction_policy: ExtractionPolicy = DEFAULT_EXTRACTION_POLICY,
    ) -> None:
        self._discovery = WebsiteDiscoveryService(policy=discovery_policy)
        self._crawl = WebsiteCrawlService(policy=crawl_policy)
        self._extraction = CompanyExtractionService(
            provider=provider, research_run_id=research_run_id, policy=extraction_policy
        )

    async def run(self, domain: str) -> CompanyResearchResult:
        discovery_result = await self._discovery.discover(domain)
        crawl_result = await self._crawl.crawl(discovery_result)
        extraction_result = await self._extraction.extract(crawl_result.documents)
        return CompanyResearchResult(
            discovery=discovery_result, crawl=crawl_result, extraction=extraction_result
        )
