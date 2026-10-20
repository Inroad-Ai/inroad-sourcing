"""Orchestrates CrawlPlanner -> ControlledCrawler -> ContentCleaner, the
crawl-stage analogue of app/services/website_discovery.py. Owns the
SafeFetcher/CrawlBudget lifecycle for the crawl stage, separate from
discovery's own (already-closed) SafeFetcher."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from app.ats.references import boards_from_documents
from app.crawl import content_cleaner
from app.crawl.controlled_crawler import ControlledCrawler
from app.crawl.crawl_planner import plan as plan_crawl
from app.domain.budget import CrawlBudget
from app.domain.website_crawl import (
    DEFAULT_CRAWL_POLICY,
    CleanDocument,
    CrawlFailureReason,
    CrawlPolicy,
    CrawlWarning,
    WebsiteCrawlResult,
)
from app.domain.website_discovery import WebsiteDiscoveryResult
from app.net.fetcher import SafeFetcher

logger = logging.getLogger(__name__)


class WebsiteCrawlService:
    def __init__(
        self,
        *,
        policy: CrawlPolicy = DEFAULT_CRAWL_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._policy = policy
        self._transport = transport

    async def crawl(self, discovery: WebsiteDiscoveryResult) -> WebsiteCrawlResult:
        started_at = datetime.now(UTC)
        logger.info("crawl.started", extra={"extra_fields": {"domain": discovery.domain}})

        seeds = plan_crawl(discovery, policy=self._policy)
        root_hostname = urlsplit(discovery.root_url).hostname or discovery.domain

        budget = CrawlBudget(self._policy)
        fetcher = SafeFetcher(self._policy, transport=self._transport)
        crawler = ControlledCrawler(
            policy=self._policy,
            root_url=discovery.root_url,
            root_hostname=root_hostname,
            fetcher=fetcher,
            budget=budget,
        )

        try:
            fetched_docs, stats, warnings = await crawler.crawl(seeds)
        finally:
            await fetcher.aclose()

        # Fetched HTML is discarded once cleaned, so ATS links have to be
        # read off it here, while it is still in memory.
        board_references = boards_from_documents(fetched_docs)

        documents: list[CleanDocument] = []
        hash_to_document_index: dict[str, int] = {}
        for doc in fetched_docs:
            try:
                clean_doc = content_cleaner.clean(
                    doc, policy=self._policy, root_hostname=root_hostname
                )
            except Exception as exc:  # noqa: BLE001 - cleaning failure is a warning, not fatal
                warnings.append(
                    CrawlWarning(
                        code=CrawlFailureReason.CLEANING_FAILED, message=str(exc), url=doc.url
                    )
                )
                continue

            if content_cleaner.canonical_out_of_scope(
                clean_doc.canonical_url, root_hostname=root_hostname
            ):
                warnings.append(
                    CrawlWarning(
                        code=CrawlFailureReason.CANONICAL_OUT_OF_SCOPE,
                        message=f"canonical URL {clean_doc.canonical_url!r} is out of scope",
                        url=clean_doc.url,
                    )
                )

            existing_index = hash_to_document_index.get(clean_doc.clean_content_hash)
            if existing_index is not None:
                survivor = documents[existing_index]
                documents[existing_index] = replace(
                    survivor,
                    duplicate_of_urls=[*survivor.duplicate_of_urls, clean_doc.normalized_url],
                )
                stats.duplicate_content += 1
                warnings.append(
                    CrawlWarning(
                        code=CrawlFailureReason.DUPLICATE_CONTENT,
                        message=f"duplicate of {survivor.normalized_url!r} within this crawl",
                        url=clean_doc.url,
                    )
                )
                continue

            hash_to_document_index[clean_doc.clean_content_hash] = len(documents)
            documents.append(clean_doc)

        for clean_document in documents:
            stats.total_clean_chars += clean_document.clean_text_length
        stats.requests_made = budget.requests_made

        completed_at = datetime.now(UTC)
        logger.info(
            "crawl.completed",
            extra={
                "extra_fields": {
                    "domain": discovery.domain,
                    "documents": len(documents),
                    "warnings": len(warnings),
                }
            },
        )

        return WebsiteCrawlResult(
            domain=discovery.domain,
            root_url=discovery.root_url,
            documents=documents,
            started_at=started_at,
            completed_at=completed_at,
            stats=stats,
            warnings=warnings,
            board_references=board_references,
        )
