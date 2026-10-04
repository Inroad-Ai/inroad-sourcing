"""Thin company-research orchestration. The arq job calls this, never
WebsiteDiscoveryService/WebsiteCrawlService directly - keeps the job from
needing to know anything about discovery or crawling internals, and gives
a future PR (LLM extraction, dossier generation) one seam to add more
research steps without touching the job."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.website_crawl import DEFAULT_CRAWL_POLICY, CrawlPolicy, WebsiteCrawlResult
from app.domain.website_discovery import DEFAULT_POLICY, DiscoveryPolicy, WebsiteDiscoveryResult
from app.services.website_crawl import WebsiteCrawlService
from app.services.website_discovery import WebsiteDiscoveryService


@dataclass(frozen=True)
class CompanyResearchResult:
    """Transient return value of one research run - not persisted
    directly; app/jobs/research_company.py decides how to map each half to
    storage."""

    discovery: WebsiteDiscoveryResult
    crawl: WebsiteCrawlResult


class CompanyResearchService:
    def __init__(
        self,
        *,
        discovery_policy: DiscoveryPolicy = DEFAULT_POLICY,
        crawl_policy: CrawlPolicy = DEFAULT_CRAWL_POLICY,
    ) -> None:
        self._discovery = WebsiteDiscoveryService(policy=discovery_policy)
        self._crawl = WebsiteCrawlService(policy=crawl_policy)

    async def run(self, domain: str) -> CompanyResearchResult:
        discovery_result = await self._discovery.discover(domain)
        crawl_result = await self._crawl.crawl(discovery_result)
        return CompanyResearchResult(discovery=discovery_result, crawl=crawl_result)
