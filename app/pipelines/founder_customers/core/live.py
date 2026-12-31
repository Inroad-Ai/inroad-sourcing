"""What a running search already has, kept in Redis next to its progress so the
status read can show it before the search ends: the customers it checked, and
the competitors and investors once their steps are done. One
key per attempt: a worker that lost the search never shows its list under the
attempt that replaced it. The final list is the stored result, not this."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from app.pipelines.founder_customers.schemas.customer_search import (
    FoundCompetitor,
    FoundCustomer,
    FoundInvestor,
)

_KEY = "customer-search:live:{}:{}"
_MARKET_KEY = "customer-search:live-market:{}:{}"
# A search ends well within this; the list is only read while it runs.
_TTL_SECONDS = 2 * 60 * 60


async def save(redis: Any, search_id: str, attempt: int, customers: list[FoundCustomer]) -> None:
    payload = json.dumps([c.model_dump(mode="json") for c in customers])
    await redis.set(_KEY.format(search_id, attempt), payload, ex=_TTL_SECONDS)


async def load(redis: Any, search_id: str, attempt: int) -> list[FoundCustomer]:
    raw = await redis.get(_KEY.format(search_id, attempt))
    if raw is None:
        return []
    text = raw.decode() if isinstance(raw, bytes) else raw
    return [FoundCustomer.model_validate(c) for c in json.loads(text)]


async def save_market(
    redis: Any,
    search_id: str,
    attempt: int,
    competitors: Sequence[FoundCompetitor],
    investors: Sequence[FoundInvestor],
) -> None:
    payload = {
        "competitors": [c.model_dump(mode="json") for c in competitors],
        "investors": [i.model_dump(mode="json") for i in investors],
    }
    key = _MARKET_KEY.format(search_id, attempt)
    await redis.set(key, json.dumps(payload), ex=_TTL_SECONDS)


async def load_market(
    redis: Any, search_id: str, attempt: int
) -> tuple[list[FoundCompetitor], list[FoundInvestor]]:
    raw = await redis.get(_MARKET_KEY.format(search_id, attempt))
    if raw is None:
        return [], []
    found = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    return (
        [FoundCompetitor.model_validate(c) for c in found["competitors"]],
        [FoundInvestor.model_validate(i) for i in found["investors"]],
    )
