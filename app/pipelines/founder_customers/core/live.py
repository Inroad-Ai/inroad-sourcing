"""The customers a running search has already checked, kept in Redis next to
its progress so the status read can show them before the search ends. One
key per attempt: a worker that lost the search never shows its list under the
attempt that replaced it. The final list is the stored result, not this."""

from __future__ import annotations

import json
from typing import Any

from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer

_KEY = "customer-search:live:{}:{}"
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
