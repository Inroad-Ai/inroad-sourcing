"""Client for Keenable's v1 search and fetch APIs (docs.keenable.ai, read
2026-12-28). Request rules are app/net/provider_http.py."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx

from app.core.olostep_gate import OlostepGate
from app.domain.web_provider import SearchHit, WebCallBudget, WebRejected
from app.net.provider_http import ProviderHttp, text

# Results asked for per search: what the other providers return.
SEARCH_LIMIT = 10


class KeenableClient:
    name = "keenable"
    can_search = True
    can_read = True

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        budget: WebCallBudget,
        timeout_seconds: float = 30.0,
        max_attempts: int = 2,
        gate: OlostepGate | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = ProviderHttp(
            provider=self.name,
            api_key=api_key,
            base_url=base_url,
            budget=budget,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            gate=gate,
            transport=transport,
            sleep=sleep,
        )
        self.host = self._http.host

    async def aclose(self) -> None:
        await self._http.aclose()

    async def scrape(self, url: str) -> str:
        # A page it cannot read still answers 200; the entry says why.
        body = await self._http.post("/fetch", {"urls": [url]})
        results = body.get("results")
        first = results[0] if isinstance(results, list) and results else None
        if not isinstance(first, dict) or first.get("error") or first.get("status", "ok") != "ok":
            raise WebRejected("fetch failed for this page")
        content = first.get("content")
        if not isinstance(content, str) or not content.strip():
            raise WebRejected("fetch returned no content")
        return content

    async def search(self, query: str) -> list[SearchHit]:
        body = await self._http.post("/search", {"query": query, "max_results": SEARCH_LIMIT})
        results = body.get("results")
        if not isinstance(results, list):
            raise WebRejected("search returned no result list")
        return [
            SearchHit(
                url=item["url"],
                title=text(item.get("title")),
                description=text(item.get("snippet")),
            )
            for item in results
            if isinstance(item, dict) and isinstance(item.get("url"), str)
        ]
