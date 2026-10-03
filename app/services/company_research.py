"""Thin company-research orchestration. The arq job calls this, never
WebsiteDiscoveryService directly - keeps the job from needing to know
anything about discovery internals, and gives a future PR (crawling, ATS
detection, dossier generation) one seam to add more research steps without
touching the job."""

from __future__ import annotations

from app.domain.website_discovery import DEFAULT_POLICY, DiscoveryPolicy, WebsiteDiscoveryResult
from app.services.website_discovery import WebsiteDiscoveryService


class CompanyResearchService:
    def __init__(self, *, policy: DiscoveryPolicy = DEFAULT_POLICY) -> None:
        self._discovery = WebsiteDiscoveryService(policy=policy)

    async def run(self, domain: str) -> WebsiteDiscoveryResult:
        return await self._discovery.discover(domain)
