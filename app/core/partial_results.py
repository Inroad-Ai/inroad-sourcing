"""What a running search has found so far, kept in Redis for its status read.
A view only: the stored result is the final word, and a later stage can still
drop or merge something."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

_TTL_SECONDS = 2 * 60 * 60

ItemT = TypeVar("ItemT", bound=BaseModel)


class PartialResults(Generic[ItemT]):
    def __init__(self, prefix: str, model: type[ItemT]) -> None:
        self._prefix = prefix
        self._model = model

    def _key(self, run_id: str) -> str:
        return f"{self._prefix}:partial:{run_id}"

    async def write(self, redis: Any, run_id: str, items: Sequence[ItemT]) -> None:
        body = json.dumps([item.model_dump(mode="json") for item in items])
        await redis.set(self._key(run_id), body, ex=_TTL_SECONDS)

    async def read(self, redis: Any, run_id: str) -> list[ItemT]:
        raw = await redis.get(self._key(run_id))
        return [] if raw is None else [self._model.model_validate(item) for item in json.loads(raw)]
