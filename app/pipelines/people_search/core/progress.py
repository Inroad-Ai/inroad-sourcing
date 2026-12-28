"""What a people search is doing, as it goes, kept in Redis for the status
read. Stage names and counts only, never a page's text or a person."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.pipelines.people_search.core.state import SearchState

_KEY = "people-search:progress:{}"
_TTL_SECONDS = 2 * 60 * 60

LABELS = {
    "plan": "Planning the search",
    "search": "Searching the web",
    "pages": "Reading pages",
    "github": "Looking for developers on GitHub",
    "gates": "Checking people",
    "employer": "Checking they still work there",
}


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def summary(stage: str, state: SearchState) -> str:
    if stage == "plan":
        if state.needs_detail:
            return "Needs more detail"
        return _count(len(state.plan.queries) if state.plan else 0, "search", "searches")
    if stage == "search":
        return _count(len(state.hits), "result", "results") + " kept"
    if stage == "pages":
        return _count(len(state.people), "person named", "people named")
    if stage == "github":
        return _count(len(state.people), "person found", "people found") + " so far"
    return _count(len(state.people), "person", "people") + " kept"


def counts(state: SearchState) -> dict[str, int]:
    return {"searches": state.searches_done, "pages_read": state.pages_read}


async def append(redis: Any, search_id: str, event: dict[str, Any]) -> None:
    key = _KEY.format(search_id)
    await redis.rpush(key, json.dumps({**event, "at": datetime.now(UTC).isoformat()}))
    await redis.expire(key, _TTL_SECONDS)


async def read(redis: Any, search_id: str) -> list[dict[str, Any]]:
    raw = await redis.lrange(_KEY.format(search_id), 0, -1)
    return [json.loads(r.decode() if isinstance(r, bytes) else r) for r in raw]
