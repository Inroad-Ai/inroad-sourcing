"""Client for Olostep's scrape and search APIs (the same two operations
inroad-api uses). The request rules (one https host, budget, gate, retries,
size cap, no key in logs) are app/net/provider_http.py, shared with the
other web providers."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

import httpx

from app.core.olostep_gate import OlostepGate
from app.domain.olostep import (
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepError,
    OlostepRejected,
    SearchHit,
)
from app.net.provider_http import ProviderHttp, text


class OlostepClient:
    name = "olostep"
    can_search = True
    can_read = True

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        budget: OlostepCallBudget,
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
        """Rendered markdown of `url`."""
        body = await self._http.post("/scrapes", {"url_to_scrape": url, "formats": ["markdown"]})
        markdown = (body.get("result") or {}).get("markdown_content")
        if not isinstance(markdown, str) or not markdown.strip():
            raise OlostepRejected("scrape returned no markdown")
        return markdown

    async def search(self, query: str) -> list[SearchHit]:
        body = await self._http.post("/searches", {"query": query})
        result = body.get("result") or {}
        # `links` is the documented field. json_content is null on a normal
        # search (the result is hosted instead) and only inline with zero data
        # retention, so it is the fallback, not the source.
        links = result.get("links")
        if links is None:
            raw = result.get("json_content")
            if not raw:
                return []
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                raise OlostepRejected("search returned malformed JSON") from None
            links = parsed.get("links", []) if isinstance(parsed, dict) else []
        if not isinstance(links, list):
            return []
        return [
            SearchHit(
                url=link["url"],
                title=text(link.get("title")),
                description=text(link.get("description")),
            )
            for link in links
            if isinstance(link, dict) and isinstance(link.get("url"), str)
        ]


__all__ = ["OlostepBudgetExceeded", "OlostepClient", "OlostepError"]
