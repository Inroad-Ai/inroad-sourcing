"""Client for Firecrawl's v2 search and scrape APIs (docs.firecrawl.dev,
api-reference/endpoint/search and /scrape, read 2026-12-24). Searches return
links only (no page content), so a search costs 2 credits per 10 results; a
markdown scrape costs 1. Request rules are app/net/provider_http.py."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx

from app.core.olostep_gate import OlostepGate
from app.domain.web_provider import SearchHit, WebCallBudget, WebRejected
from app.net.provider_http import ProviderHttp, text

# Results asked for per search: what Olostep returns, at Firecrawl's lowest price.
SEARCH_LIMIT = 10


class FirecrawlClient:
    name = "firecrawl"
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
            out_of_credits=(402,),
            # Firecrawl's 403 is about the page (terms, blocked content), not the key.
            auth_errors=(401,),
        )
        self.host = self._http.host

    async def aclose(self) -> None:
        await self._http.aclose()

    async def scrape(self, url: str) -> str:
        body = await self._http.post("/scrape", {"url": url, "formats": ["markdown"]})
        data = body.get("data")
        markdown = data.get("markdown") if isinstance(data, dict) else None
        if body.get("success") is False or not isinstance(markdown, str) or not markdown.strip():
            raise WebRejected("scrape returned no markdown")
        return markdown

    async def search(self, query: str) -> list[SearchHit]:
        body = await self._http.post("/search", {"query": query, "limit": SEARCH_LIMIT})
        if body.get("success") is False:
            raise WebRejected("search was refused")
        data = body.get("data")
        results = data.get("web") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return []
        return [
            SearchHit(
                url=item["url"],
                title=text(item.get("title")),
                description=text(item.get("description")),
            )
            for item in results
            if isinstance(item, dict) and isinstance(item.get("url"), str)
        ]
