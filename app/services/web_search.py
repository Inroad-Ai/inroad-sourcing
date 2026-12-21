"""A pool of web search providers, tried in the configured order. The next one
is asked when one is down, over its daily cap, or returns too little; results
are merged and repeats dropped. Adding a provider is one client and one entry
in api/web.py."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from app.domain.olostep import SearchHit

logger = logging.getLogger(__name__)

# Fewer usable results than this and the next provider is asked too.
ENOUGH_HITS = 5


class SearchProvider(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...


@dataclass(frozen=True)
class SearchOutcome:
    hits: list[SearchHit]
    used: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


class SearchPool:
    def __init__(
        self, providers: Sequence[tuple[str, SearchProvider]], redis: Any, *, daily_cap: int
    ) -> None:
        self._providers = providers
        self._redis = redis
        self._cap = daily_cap

    async def search(self, query: str) -> SearchOutcome:
        hits: dict[str, SearchHit] = {}
        used: list[str] = []
        failed: list[str] = []
        for name, provider in self._providers:
            if await self._over_cap(name):
                continue
            try:
                found = await provider.search(query)
            except Exception as exc:  # noqa: BLE001 - one provider down is why there is a pool
                logger.warning(
                    "web_search.provider_failed",
                    extra={"extra_fields": {"provider": name, "error": type(exc).__name__}},
                )
                failed.append(name)
                continue
            used.append(name)
            for hit in found:
                hits.setdefault(hit.url, hit)
            if len(hits) >= ENOUGH_HITS:
                break
        return SearchOutcome(list(hits.values()), used, failed)

    async def _over_cap(self, provider: str) -> bool:
        if self._cap <= 0:
            return False
        key = f"web-search:{provider}:{datetime.now(UTC):%Y%m%d}"
        try:
            count = await self._redis.incr(key)
            if count == 1:
                await self._redis.expire(key, 2 * 24 * 3600)
        except Exception:  # noqa: BLE001 - without Redis the per-run budgets still hold
            logger.warning("web_search.cap_unavailable")
            return False
        return count > self._cap
