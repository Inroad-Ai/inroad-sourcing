"""Which web provider keys are set aside, kept in Redis so every worker sees
the same state. A key that ran out of credits waits for the next UTC day (free
plans refill monthly, but a daily look costs one call); a key the provider
refused waits a day. Keys are stored by their short id (key_id), never in full.

The pool reads this once per provider when it first needs it, then keeps what
it learns itself. Redis trouble never blocks a call: with no answer every key
counts as usable, and the pool still remembers what it saw in its own run."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

logger = logging.getLogger(__name__)

Reason = Literal["empty", "refused"]
_REFUSED_SECONDS = 24 * 3600
# Days of answered counts kept for the admin usage charts, today included.
HISTORY_DAYS = 30


def _key(provider: str, kid: str, reason: Reason) -> str:
    return f"web:key:{provider}:{kid}:{reason}"


def _answered(provider: str, now: datetime) -> str:
    return f"web:answered:{provider}:{now:%Y%m%d}"


def _until_tomorrow(now: datetime) -> int:
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(int((tomorrow - now).total_seconds()), 60)


class WebKeyState:
    def __init__(self, redis: Any, *, clock: Any = None) -> None:
        self._redis = redis
        self._clock = clock or (lambda: datetime.now(UTC))

    async def mark(self, provider: str, kid: str, reason: Reason) -> None:
        if self._redis is None:
            return
        seconds = _until_tomorrow(self._clock()) if reason == "empty" else _REFUSED_SECONDS
        try:
            await self._redis.set(_key(provider, kid, reason), "1", ex=seconds)
        except Exception:  # noqa: BLE001 - the pool still skips the key in this run
            logger.warning("web_keys.unavailable", extra={"extra_fields": {"provider": provider}})

    async def count_answer(self, provider: str) -> None:
        if self._redis is None:
            return
        key = _answered(provider, self._clock())
        try:
            if await self._redis.incr(key) == 1:
                await self._redis.expire(key, (HISTORY_DAYS + 1) * 24 * 3600)
        except Exception:  # noqa: BLE001 - a lost count only affects the status view
            logger.warning("web_keys.unavailable", extra={"extra_fields": {"provider": provider}})

    async def answered_today(self, provider: str) -> int:
        if self._redis is None:
            return 0
        try:
            return int(await self._redis.get(_answered(provider, self._clock())) or 0)
        except Exception:  # noqa: BLE001 - shown as zero in the status view
            return 0

    async def answered_by_day(self, providers: list[str]) -> list[tuple[date, str, int]]:
        """Answered calls per UTC day and provider, oldest first. Only days with
        a count are listed."""
        if self._redis is None or not providers:
            return []
        now = self._clock()
        slots = [
            (now - timedelta(days=back), provider)
            for back in range(HISTORY_DAYS - 1, -1, -1)
            for provider in providers
        ]
        try:
            counts = await self._redis.mget([_answered(name, day) for day, name in slots])
        except Exception:  # noqa: BLE001 - the admin view shows no history
            logger.warning("web_keys.unavailable", extra={"extra_fields": {"provider": "all"}})
            return []
        return [
            (day.date(), name, int(n)) for (day, name), n in zip(slots, counts, strict=True) if n
        ]

    async def reasons(self, provider: str, kids: list[str]) -> dict[str, Reason | None]:
        """Each key id's current reason for being set aside, or None."""
        out: dict[str, Reason | None] = {kid: None for kid in kids}
        if self._redis is None:
            return out
        try:
            for kid in kids:
                for reason in ("empty", "refused"):
                    if await self._redis.exists(_key(provider, kid, reason)):
                        out[kid] = reason  # type: ignore[assignment]
        except Exception:  # noqa: BLE001 - unknown state is shown as usable
            logger.warning("web_keys.unavailable", extra={"extra_fields": {"provider": provider}})
        return out
