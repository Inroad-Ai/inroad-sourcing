"""Client for TinyFish's Search and Fetch APIs (docs.tinyfish.ai, read
2026-12-28). They sit on two hosts, so this holds one sender for each, sharing
the run budget and the gate. Request rules are app/net/provider_http.py."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.core.olostep_gate import OlostepGate
from app.domain.web_provider import SearchHit, WebCallBudget, WebRejected
from app.net.provider_http import ProviderHttp, text


def _allowance_used(body: dict[str, Any]) -> bool:
    """A used-up daily allowance is also a 429; only the body tells it apart
    from too many calls a minute."""
    error = body.get("error")
    details = error.get("details") if isinstance(error, dict) else None
    return isinstance(details, dict) and details.get("reason") == "free_allowance_exhausted"


class TinyFishClient:
    name = "tinyfish"
    can_search = True
    can_read = True

    def __init__(
        self,
        *,
        api_key: str,
        search_url: str,
        fetch_url: str,
        budget: WebCallBudget,
        timeout_seconds: float = 30.0,
        max_attempts: int = 2,
        gate: OlostepGate | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        def sender(base_url: str) -> ProviderHttp:
            return ProviderHttp(
                provider=self.name,
                api_key=api_key,
                base_url=base_url,
                budget=budget,
                timeout_seconds=timeout_seconds,
                max_attempts=max_attempts,
                gate=gate,
                transport=transport,
                sleep=sleep,
                key_header="X-API-Key",
                spent_rate_limit=_allowance_used,
            )

        self._search = sender(search_url)
        self._fetch = sender(fetch_url)

    async def aclose(self) -> None:
        await self._search.aclose()
        await self._fetch.aclose()

    async def scrape(self, url: str) -> str:
        # A page it cannot read still answers 200, with the URL under `errors`.
        body = await self._fetch.post("", {"urls": [url], "format": "markdown"}, operation="fetch")
        results = body.get("results")
        first = results[0] if isinstance(results, list) and results else None
        markdown = first.get("text") if isinstance(first, dict) else None
        if not isinstance(markdown, str) or not markdown.strip():
            raise WebRejected("fetch returned no text")
        return markdown

    async def search(self, query: str) -> list[SearchHit]:
        body = await self._search.get("", {"query": query}, operation="search")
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
