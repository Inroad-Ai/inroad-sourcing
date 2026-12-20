"""Web search for the customer search's stages, through Olostep, with
results cached in Redis so a repeated search costs nothing. A failed search
returns no results and is counted; it never fails the stage."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Protocol

from app.domain.olostep import (
    SEARCH_CREDITS,
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepError,
    SearchHit,
)

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 6 * 3600


class SearchClient(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...


class SearchCache(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...


class WebSearch:
    def __init__(
        self,
        client: SearchClient,
        budget: OlostepCallBudget,
        cache: SearchCache | None = None,
        label: str = "",
    ) -> None:
        # Keeps two searches' counts apart in the run's usage.
        self._label = label
        self._client = client
        self._budget = budget
        self._cache = cache
        self.searches = 0
        self.cache_hits = 0
        self.failures = 0

    async def search(self, query: str) -> list[SearchHit]:
        key = "sourcing:customer-search:search:" + hashlib.sha256(query.encode()).hexdigest()
        cached = await self._cached(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        try:
            hits = await self._client.search(query)
        except OlostepBudgetExceeded:
            return []
        except OlostepError as exc:
            self.failures += 1
            logger.warning(
                "customer_search.web_search_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )
            return []
        self.searches += 1
        await self._store(key, hits)
        return hits

    @property
    def is_down(self) -> bool:
        """Every search so far failed: no results then means nothing."""
        return self.failures > 0 and self.searches + self.cache_hits == 0

    def usage(self) -> dict[str, int]:
        return {
            # Billed per request sent, retries included: the budget counts them.
            "olostep_credits": self._budget.calls * SEARCH_CREDITS,
            f"{self._label}olostep_searches": self._budget.calls,
            f"{self._label}web_searches": self.searches,
            f"{self._label}web_search_cache_hits": self.cache_hits,
            f"{self._label}web_search_failures": self.failures,
        }

    async def _cached(self, key: str) -> list[SearchHit] | None:
        if self._cache is None:
            return None
        try:
            raw = await self._cache.get(key)
            if raw is None:
                return None
            return [
                SearchHit(url=h["url"], title=h.get("title"), description=h.get("description"))
                for h in json.loads(raw)
            ]
        except Exception:  # noqa: BLE001 - an unreadable entry is a miss
            return None

    async def _store(self, key: str, hits: list[SearchHit]) -> None:
        if self._cache is None:
            return
        payload = [{"url": h.url, "title": h.title, "description": h.description} for h in hits]
        try:
            await self._cache.set(key, json.dumps(payload), CACHE_TTL_SECONDS)
        except Exception:  # noqa: BLE001 - a cache write failure only costs reuse
            logger.warning("customer_search.web_search_cache_write_failed")
