"""Client for Tavily's search API (docs.tavily.com, api-reference/endpoint/
search, read 2026-12-24). Search only: Tavily's extract endpoint is weaker
than the other providers' page reads, so the pool never asks Tavily to read
a page. A basic search costs 1 credit. 432 and 433 mean the key's plan or
pay-as-you-go limit is reached. Request rules are app/net/provider_http.py."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx

from app.core.olostep_gate import OlostepGate
from app.domain.web_provider import SearchHit, WebCallBudget, WebRejected
from app.net.provider_http import ProviderHttp, text

SEARCH_LIMIT = 10


class TavilyClient:
    name = "tavily"
    can_search = True
    can_read = False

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
            out_of_credits=(432, 433),
            auth_errors=(401,),
        )
        self.host = self._http.host

    async def aclose(self) -> None:
        await self._http.aclose()

    async def scrape(self, url: str) -> str:
        raise WebRejected("tavily does not read pages")

    async def search(self, query: str) -> list[SearchHit]:
        body = await self._http.post("/search", {"query": query, "max_results": SEARCH_LIMIT})
        results = body.get("results")
        if not isinstance(results, list):
            return []
        return [
            SearchHit(
                url=item["url"],
                title=text(item.get("title")),
                description=text(item.get("content")),
            )
            for item in results
            if isinstance(item, dict) and isinstance(item.get("url"), str)
        ]
