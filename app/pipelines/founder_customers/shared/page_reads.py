"""Page reads for the customer search, through Olostep (rendered markdown,
so pages built by JavaScript read too), cached in Redis so a page read again
within a day costs nothing. A failed read is None and is counted; it never
fails the stage."""

from __future__ import annotations

import hashlib
import logging
from typing import Protocol

from app.domain.olostep import (
    SCRAPE_CREDITS,
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepError,
)
from app.pipelines.founder_customers.shared.web_search import SearchCache

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 24 * 3600


class ScrapeClient(Protocol):
    async def scrape(self, url: str) -> str: ...


class PageReads:
    def __init__(
        self,
        client: ScrapeClient,
        budget: OlostepCallBudget,
        cache: SearchCache | None = None,
        label: str = "",
    ) -> None:
        # Keeps two readers' counts apart in the run's usage.
        self._client = client
        self._budget = budget
        self._cache = cache
        self._label = label
        self.reads = 0
        self.cache_hits = 0
        self.failures = 0

    async def read(self, url: str) -> str | None:
        key = "sourcing:customer-search:page:" + hashlib.sha256(url.encode()).hexdigest()
        cached = await self._cached(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        try:
            markdown = await self._client.scrape(url)
        except OlostepBudgetExceeded:
            return None
        except OlostepError as exc:
            self.failures += 1
            logger.warning(
                "customer_search.page_read_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )
            return None
        self.reads += 1
        await self._store(key, markdown)
        return markdown

    def usage(self) -> dict[str, int]:
        return {
            "olostep_credits": self._budget.calls * SCRAPE_CREDITS,
            f"{self._label}olostep_page_reads": self._budget.calls,
            f"{self._label}page_reads": self.reads,
            f"{self._label}page_read_cache_hits": self.cache_hits,
            f"{self._label}page_read_failures": self.failures,
        }

    async def _cached(self, key: str) -> str | None:
        if self._cache is None:
            return None
        try:
            return await self._cache.get(key)
        except Exception:  # noqa: BLE001 - an unreadable entry is a miss
            return None

    async def _store(self, key: str, markdown: str) -> None:
        if self._cache is None:
            return
        try:
            await self._cache.set(key, markdown, CACHE_TTL_SECONDS)
        except Exception:  # noqa: BLE001 - a cache write failure only costs reuse
            logger.warning("customer_search.page_read_cache_write_failed")
