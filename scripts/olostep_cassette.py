"""Record and replay Olostep for the local matching eval
(inroad-docs docs/proposals/matching-v2-2026-10-31.md section 5.3).

`record` sends every request to the real client and saves the answer;
`replay` answers from the file and never touches the network; `extend`
answers from the file when it can and records what it cannot, so a phase
that changes some queries pays only for those. Replay
reserves the run's budget exactly like the real client, so calls, budget
stops and usage read the same as in the recorded run. A replayed request
that was never recorded fails as if Olostep were unavailable and is counted
in the file's `misses`, so a changed query shows up instead of silently
costing nothing. `max_live` caps the live requests one recording may send
(kept in the file, so a restarted worker keeps counting); past it, a request
fails as if the run's budget were spent."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Protocol

from app.domain.olostep import (
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepUnavailable,
    SearchHit,
)

logger = logging.getLogger(__name__)

CassetteMode = Literal["record", "replay", "extend"]


class OlostepLike(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...

    async def scrape(self, url: str) -> str: ...

    async def aclose(self) -> None: ...


class Cassette:
    """One file shared by every client in the worker process. Writes are
    atomic (temp file, then rename) so a killed worker never leaves half a
    file."""

    def __init__(self, path: Path, mode: CassetteMode, *, max_live: int | None = None) -> None:
        self.path = path
        self.mode = mode
        self._max_live = max_live
        self._lock = asyncio.Lock()
        data = json.loads(path.read_text()) if path.exists() else {}
        self._search: dict[str, list[dict[str, Any]]] = data.get("search", {})
        self._scrape: dict[str, str] = data.get("scrape", {})
        self._misses: dict[str, int] = data.get("misses", {})
        self.live_calls: int = data.get("live_calls", 0)
        if mode == "replay" and not path.exists():
            raise FileNotFoundError(f"no cassette to replay at {path}")

    def search(self, query: str) -> list[SearchHit] | None:
        hits = self._search.get(query)
        return None if hits is None else [SearchHit(**hit) for hit in hits]

    def scrape(self, url: str) -> str | None:
        return self._scrape.get(url)

    async def put_search(self, query: str, hits: list[SearchHit]) -> None:
        self._search[query] = [
            {"url": h.url, "title": h.title, "description": h.description} for h in hits
        ]
        await self._save()

    async def put_scrape(self, url: str, text: str) -> None:
        self._scrape[url] = text
        await self._save()

    async def reserve_live(self) -> None:
        if self._max_live is not None and self.live_calls >= self._max_live:
            raise OlostepBudgetExceeded(f"recording ceiling of {self._max_live} live calls reached")
        self.live_calls += 1
        await self._save()

    async def miss(self, key: str) -> None:
        logger.warning("olostep_cassette.miss", extra={"extra_fields": {"key": key}})
        self._misses[key] = self._misses.get(key, 0) + 1
        await self._save()

    async def _save(self) -> None:
        async with self._lock:
            payload = {
                "search": self._search,
                "scrape": self._scrape,
                "misses": self._misses,
                "live_calls": self.live_calls,
            }
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=1, sort_keys=True))
            os.replace(tmp, self.path)


class CassetteOlostep:
    """Same interface as OlostepClient. `live` is the real client in record
    mode and None in replay mode."""

    def __init__(
        self, cassette: Cassette, *, budget: OlostepCallBudget, live: OlostepLike | None
    ) -> None:
        self._cassette = cassette
        self._budget = budget
        self._live = live

    async def search(self, query: str) -> list[SearchHit]:
        recorded = self._cassette.search(query) if self._cassette.mode == "extend" else None
        if recorded is not None:
            self._budget.reserve()
            return recorded
        if self._live is not None:
            await self._cassette.reserve_live()
            live_hits = await self._live.search(query)
            await self._cassette.put_search(query, live_hits)
            return live_hits
        self._budget.reserve()
        hits = self._cassette.search(query)
        if hits is None:
            await self._cassette.miss(f"search:{query}")
            raise OlostepUnavailable("not in the cassette")
        return hits

    async def scrape(self, url: str) -> str:
        recorded = self._cassette.scrape(url) if self._cassette.mode == "extend" else None
        if recorded is not None:
            self._budget.reserve()
            return recorded
        if self._live is not None:
            await self._cassette.reserve_live()
            live_text = await self._live.scrape(url)
            await self._cassette.put_scrape(url, live_text)
            return live_text
        self._budget.reserve()
        text = self._cassette.scrape(url)
        if text is None:
            await self._cassette.miss(f"scrape:{url}")
            raise OlostepUnavailable("not in the cassette")
        return text

    async def aclose(self) -> None:
        if self._live is not None:
            await self._live.aclose()


def client_factory(
    cassette: Cassette, live_factory: Callable[..., OlostepLike]
) -> Callable[..., CassetteOlostep]:
    """Wraps a client constructor (OlostepClient, or the discovery job's
    `_client`) so every client it builds goes through the cassette."""

    def build(*args: Any, **kwargs: Any) -> CassetteOlostep:
        budget = kwargs.get("budget") or args[0]
        live = live_factory(*args, **kwargs) if cassette.mode != "replay" else None
        return CassetteOlostep(cassette, budget=budget, live=live)

    return build
