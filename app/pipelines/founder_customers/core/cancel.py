"""A caller asking a search to stop. A flag in Redis, which the job reads
while it runs; if Redis loses it the search only runs to its normal end."""

from __future__ import annotations

from typing import Any

_KEY = "customer-search:cancel:{}"
_TTL_SECONDS = 2 * 60 * 60


async def request(redis: Any, search_id: str) -> None:
    await redis.set(_KEY.format(search_id), "1", ex=_TTL_SECONDS)


async def requested(redis: Any, search_id: str) -> bool:
    return await redis.get(_KEY.format(search_id)) is not None
