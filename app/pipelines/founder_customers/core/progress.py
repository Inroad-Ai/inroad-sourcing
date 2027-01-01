"""What a customer search is doing, as it goes: one event when each stage
starts and one when it ends, kept in Redis for the search's status read.
Public names and counts only, never a page's text or a person."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.pipelines.founder_customers.core.state import SearchState

_KEY = "customer-search:progress:{}"
# A search ends well within this; the progress is only read while it runs.
_TTL_SECONDS = 2 * 60 * 60
_SHOWN = 3

LABELS = {
    "plan": "Planning the search",
    "competitors": "Looking for products like yours",
    "customers": "Gathering possible customers",
    "one_list": "Making one list",
    "research": "Reading each one to check the fit",
    "contacts": "Finding who to contact",
    "investors": "Looking for who funds them",
    "given": "Taking the companies to check",
}


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _names(items: list[Any]) -> str:
    names = [i.name for i in items[:_SHOWN]]
    more = len(items) - len(names)
    return ", ".join(names) + (f" and {more} more" if more > 0 else "")


def summary(stage: str, state: SearchState) -> str:
    """What the stage found, in a sentence."""
    customers = state.customers
    if stage == "plan":
        types = len(state.plan.customer_types) if state.plan else 0
        return _count(types, "kind of customer", "kinds of customer") + " to look for"
    if stage == "competitors":
        found = _count(len(state.competitors), "competitor", "competitors") + " found"
        return f"{found}: {_names(state.competitors)}" if state.competitors else found
    if stage == "investors":
        found = _count(len(state.investors), "investor", "investors") + " found"
        return f"{found}: {_names(state.investors)}" if state.investors else found
    if stage == "given":
        return _count(len(customers), "company", "companies") + " to check"
    if stage == "customers":
        seen = len(state.leads) + len(customers)
        found = _count(seen, "possible customer", "possible customers") + " gathered"
        return f"{found}: {_names(customers)}" if customers else found
    if stage == "one_list":
        listed = _count(len(customers), "possible customer", "possible customers") + " on the list"
        return f"{listed}: {_names(customers)}" if customers else listed
    if stage == "research":
        kept = _count(len(customers), "likely customer", "likely customers")
        return f"{kept} after reading their sites: {_names(customers)}" if customers else kept
    return _count(len(customers), "customer", "customers") + " checked"


async def append(redis: Any, search_id: str, event: dict[str, Any]) -> None:
    key = _KEY.format(search_id)
    await redis.rpush(key, json.dumps({**event, "at": datetime.now(UTC).isoformat()}))
    await redis.expire(key, _TTL_SECONDS)


async def read(redis: Any, search_id: str) -> list[dict[str, Any]]:
    raw = await redis.lrange(_KEY.format(search_id), 0, -1)
    return [json.loads(r.decode() if isinstance(r, bytes) else r) for r in raw]
