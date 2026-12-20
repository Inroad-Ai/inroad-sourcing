"""The people a running search has found so far, kept in Redis for the status
read. The checks have run on them, but the stored result is the final word: a
later stage can still drop or merge someone."""

from __future__ import annotations

import json
from typing import Any

from app.pipelines.people_search.schemas.search import FoundPerson

_KEY = "people-search:partial:{}"
_TTL_SECONDS = 2 * 60 * 60


async def write(redis: Any, search_id: str, people: list[FoundPerson]) -> None:
    body = json.dumps([p.model_dump(mode="json") for p in people])
    await redis.set(_KEY.format(search_id), body, ex=_TTL_SECONDS)


async def read(redis: Any, search_id: str) -> list[FoundPerson]:
    raw = await redis.get(_KEY.format(search_id))
    if raw is None:
        return []
    return [FoundPerson.model_validate(p) for p in json.loads(raw)]
