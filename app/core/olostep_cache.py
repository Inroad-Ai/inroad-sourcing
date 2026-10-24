"""Redis-backed OlostepCache (app/services/source_augmentation.py). Holds
only public pages and search results for companies' own domains, so it is
shared across runs and callers; entries expire after the policy's TTL."""

from __future__ import annotations

from typing import Any


class RedisOlostepCache:
    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def get(self, key: str) -> str | None:
        value = await self._redis.get(key)
        if value is None:
            return None
        return value.decode("utf-8") if isinstance(value, bytes) else str(value)

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        await self._redis.set(key, value, ex=ttl_seconds)
