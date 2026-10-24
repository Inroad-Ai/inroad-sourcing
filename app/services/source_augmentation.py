"""Fills the gaps a first-party crawl left, through Olostep, before
extraction. Runs only when a research run has an Olostep budget; with none,
CompanyResearchService never builds it.

For each action from app/crawl/source_gaps.py:
- SEARCH: one site-restricted Olostep search; its on-domain, non-editorial,
  robots-allowed hits of the missing page type are fetched by the
  first-party crawler (same SafeFetcher, host containment and robots as the
  crawl). Only a hit the crawler can't read is rendered through Olostep.
- SCRAPE: a rendered fetch of an official page the crawl read too little of,
  if robots.txt allows the path. It replaces the thin document.

Everything lands as an ordinary CleanDocument, deduplicated by URL and by
content hash against what the crawl already has, with its provider recorded
in metadata. Olostep failures never fail the run: they are counted and the
crawl's documents stand."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from app.crawl import content_cleaner
from app.crawl.controlled_crawler import ControlledCrawler
from app.crawl.markdown_document import document_from_markdown
from app.crawl.source_gaps import OlostepAction, plan_actions, select_hits
from app.discovery.prioritizer import priority_for
from app.domain.budget import CrawlBudget
from app.domain.olostep import (
    ACQUIRED_VIA_CRAWLER,
    DEFAULT_OLOSTEP_POLICY,
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepError,
    OlostepOperation,
    OlostepPolicy,
    OlostepUsage,
    SearchHit,
)
from app.domain.website_crawl import (
    CleanDocument,
    CrawlPolicy,
    CrawlProvenance,
    CrawlTarget,
    WebsiteCrawlResult,
)
from app.domain.website_discovery import PageType, SiteScope, WebsiteDiscoveryResult
from app.net.fetcher import SafeFetcher

logger = logging.getLogger(__name__)


class OlostepProvider(Protocol):
    async def scrape(self, url: str) -> str: ...
    async def search(self, query: str) -> list[SearchHit]: ...


class OlostepCache(Protocol):
    """Shared across runs and callers: it only ever holds public pages and
    search results for a company's own domain."""

    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...


def cache_key(operation: OlostepOperation, target: str) -> str:
    digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:32]
    return f"sourcing:olostep:v1:{operation.value}:{digest}"


class SourceAugmentationService:
    def __init__(
        self,
        *,
        olostep: OlostepProvider,
        crawl_policy: CrawlPolicy,
        policy: OlostepPolicy = DEFAULT_OLOSTEP_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
        cache: OlostepCache | None = None,
        budget: OlostepCallBudget | None = None,
    ) -> None:
        self._olostep = olostep
        self._crawl_policy = crawl_policy
        self._policy = policy
        self._transport = transport
        self._cache = cache
        self._budget = budget
        self.usage = OlostepUsage(max_calls=policy.max_calls)

    async def augment(
        self, discovery: WebsiteDiscoveryResult, crawl: WebsiteCrawlResult
    ) -> WebsiteCrawlResult:
        domain = discovery.domain
        actions = plan_actions(crawl.documents, domain=domain, policy=self._policy)
        self.usage.gaps = [action.reason for action in actions]
        if not actions:
            return replace(crawl, augmentation=self.usage.to_dict())

        documents = list(crawl.documents)
        known_urls = {doc.normalized_url for doc in documents}
        known_urls.update(url for doc in documents for url in doc.duplicate_of_urls)
        hashes = {doc.clean_content_hash for doc in documents}
        root_hostname = urlsplit(discovery.root_url).hostname or domain

        fetcher = SafeFetcher(self._crawl_policy, transport=self._transport)
        crawler = ControlledCrawler(
            policy=replace(self._crawl_policy, max_depth=0),
            root_url=discovery.root_url,
            root_hostname=root_hostname,
            fetcher=fetcher,
            budget=CrawlBudget(replace(self._crawl_policy, max_pages=self._extra_pages())),
        )
        try:
            await crawler.crawl([])  # loads robots.txt, fetches nothing else
            for action in actions:
                try:
                    if action.operation is OlostepOperation.SEARCH:
                        await self._search(action, domain, crawler, documents, known_urls, hashes)
                    else:
                        await self._scrape_thin(action, crawler, documents, hashes)
                except OlostepBudgetExceeded:
                    self.usage.refused.append(f"budget: {action.reason}")
                    break
                except OlostepError as exc:
                    self.usage.failures += 1
                    logger.warning(
                        "olostep.action_failed",
                        extra={
                            "extra_fields": {
                                "operation": action.operation.value,
                                "reason": action.reason,
                                "error": type(exc).__name__,
                                "detail": str(exc)[:80],
                            }
                        },
                    )
        finally:
            await fetcher.aclose()

        if self._budget is not None:
            self.usage.calls = self._budget.calls
        stats = replace(crawl.stats)
        stats.total_clean_chars = sum(doc.clean_text_length for doc in documents)
        return replace(crawl, documents=documents, stats=stats, augmentation=self.usage.to_dict())

    def _extra_pages(self) -> int:
        return max(self._policy.max_searches * self._policy.max_hits_per_search, 1)

    async def _search(
        self,
        action: OlostepAction,
        domain: str,
        crawler: ControlledCrawler,
        documents: list[CleanDocument],
        known_urls: set[str],
        hashes: set[str],
    ) -> None:
        assert action.gap is not None
        hits = await self._cached_search(action.target)
        picked = select_hits(
            hits,
            gap=action.gap,
            domain=domain,
            known_urls=known_urls,
            robots_allows=crawler.robots.is_allowed,
            policy=self._policy,
        )
        if not picked:
            self.usage.refused.append(f"no usable hit: {action.reason}")
            return
        for url, normalized, page_type in picked:
            doc = await self._fetch_first_party(crawler, url, normalized, page_type)
            if doc is None or doc.clean_text_length < self._policy.thin_page_chars:
                # The crawler can't read it either: render it, budget allowing.
                markdown = await self._cached_scrape(url)
                doc = self._from_markdown(url, normalized, page_type, markdown, action.reason)
            else:
                doc = replace(
                    doc,
                    metadata={
                        **doc.metadata,
                        "acquired_via": ACQUIRED_VIA_CRAWLER,
                        "discovered_via": "olostep_search",
                    },
                )
            self._add(doc, documents, hashes)

    async def _scrape_thin(
        self,
        action: OlostepAction,
        crawler: ControlledCrawler,
        documents: list[CleanDocument],
        hashes: set[str],
    ) -> None:
        if not crawler.robots.is_allowed(urlsplit(action.target).path or "/"):
            self.usage.refused.append(f"robots: {action.target}")
            return
        index = next(i for i, doc in enumerate(documents) if doc.final_url == action.target)
        thin = documents[index]
        markdown = await self._cached_scrape(action.target)
        doc = self._from_markdown(
            thin.final_url, thin.normalized_url, thin.page_type, markdown, action.reason
        )
        if doc.clean_text_length <= thin.clean_text_length:
            self.usage.refused.append(f"no more text: {action.target}")
            return
        if doc.clean_content_hash in hashes:
            self.usage.duplicates_skipped += 1
            return
        hashes.discard(thin.clean_content_hash)
        hashes.add(doc.clean_content_hash)
        documents[index] = replace(doc, duplicate_of_urls=list(thin.duplicate_of_urls))
        self.usage.documents_replaced += 1

    async def _fetch_first_party(
        self, crawler: ControlledCrawler, url: str, normalized: str, page_type: PageType
    ) -> CleanDocument | None:
        target = CrawlTarget(
            url=url,
            normalized_url=normalized,
            page_type=page_type,
            priority=priority_for(page_type),
            discovered_via=CrawlProvenance.DISCOVERY_SEED,
            scope=SiteScope.ROOT_SITE,
            depth=0,
        )
        fetched, _stats, _warnings = await crawler.crawl([target])
        if not fetched:
            return None
        try:
            return content_cleaner.clean(
                fetched[0],
                policy=self._crawl_policy,
                root_hostname=urlsplit(url).hostname or "",
            )
        except Exception:  # noqa: BLE001 - unreadable here means "let Olostep render it"
            return None

    def _add(self, doc: CleanDocument, documents: list[CleanDocument], hashes: set[str]) -> None:
        if doc.clean_content_hash in hashes:
            self.usage.duplicates_skipped += 1
            return
        hashes.add(doc.clean_content_hash)
        documents.append(doc)
        self.usage.documents_added += 1

    def _from_markdown(
        self, url: str, normalized: str, page_type: PageType, markdown: str, reason: str
    ) -> CleanDocument:
        return document_from_markdown(
            url=url,
            normalized_url=normalized,
            page_type=page_type,
            markdown=markdown[: self._policy.max_markdown_chars],
            fetched_at=datetime.now(UTC),
            max_chars=self._crawl_policy.max_clean_text_chars,
            operation=OlostepOperation.SCRAPE,
            reason=reason,
        )

    async def _cached_search(self, query: str) -> list[SearchHit]:
        key = cache_key(OlostepOperation.SEARCH, query)
        cached = await self._cache_get(key)
        if cached is not None:
            try:
                parsed = [SearchHit(url=h["url"], title=h.get("title")) for h in json.loads(cached)]
            except (ValueError, TypeError, KeyError, AttributeError):
                parsed = None  # an unreadable entry is a miss, never a failed run
            if parsed is not None:
                self.usage.cache_hits += 1
                return parsed
        self.usage.searches += 1
        hits = await self._olostep.search(query)
        await self._cache_set(key, json.dumps([{"url": h.url, "title": h.title} for h in hits]))
        return hits

    async def _cached_scrape(self, url: str) -> str:
        key = cache_key(OlostepOperation.SCRAPE, url)
        cached = await self._cache_get(key)
        if cached is not None:
            self.usage.cache_hits += 1
            return cached
        self.usage.scrapes += 1
        markdown = await self._olostep.scrape(url)
        await self._cache_set(key, markdown[: self._policy.max_markdown_chars])
        return markdown

    async def _cache_get(self, key: str) -> str | None:
        if self._cache is None:
            return None
        try:
            return await self._cache.get(key)
        except Exception:  # noqa: BLE001 - a cache outage only costs a call
            return None

    async def _cache_set(self, key: str, value: str) -> None:
        if self._cache is None:
            return
        with contextlib.suppress(Exception):  # see _cache_get
            await self._cache.set(key, value, self._policy.cache_ttl_seconds)
