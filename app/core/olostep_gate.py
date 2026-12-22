"""Shared Olostep protection, kept in Redis so every worker sees the same
state: a circuit breaker and a daily call cap.

Breaker: after `threshold` consecutive failures (timeouts, 5xx, 504) it opens
and refuses calls for `cooldown_seconds`, so a day Olostep is down costs
research one quick refusal per call instead of a 30s wait each. When the
cooldown ends one probe call is let through; a success closes it, a failure
re-opens it.

Daily cap: one counter per UTC day. 0 means no cap. Once reached, calls are
refused until tomorrow.

Redis trouble never blocks research: with no answer from Redis the gate lets
the call through (the per-run budget still applies) and logs once per call."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.rate_gate import RateGateDenied, RateGateError, RedisRateGate
from app.domain.signal_policy import RateGatePolicy

logger = logging.getLogger(__name__)

_FAILS = "olostep:breaker:fails"
_OPEN = "olostep:breaker:open"
_PROBE = "olostep:breaker:probe"


class OlostepGateClosed(Exception):
    """The call was refused before it was sent. `reason` is breaker_open or daily_cap."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OlostepGate:
    def __init__(
        self,
        redis: Any,
        *,
        threshold: int = 3,
        cooldown_seconds: int = 300,
        max_calls_per_day: int = 0,
        pace: Any = None,
        pace_max_wait_seconds: float = 30.0,
    ) -> None:
        self._redis = redis
        # Spaces calls across every worker: the account's rate limit is shared.
        self._pace = pace
        self._pace_wait = pace_max_wait_seconds
        self._threshold = threshold
        self._cooldown = cooldown_seconds
        self._max_per_day = max_calls_per_day

    async def before_call(self) -> None:
        """Raises OlostepGateClosed to refuse the call."""
        try:
            if await self._redis.exists(_OPEN):
                raise OlostepGateClosed("breaker_open")
            if await self._redis.exists(_FAILS) and await self._probe_is_taken():
                raise OlostepGateClosed("breaker_open")
            if self._max_per_day > 0:
                key = f"olostep:day:{datetime.now(UTC):%Y%m%d}"
                used = await self._redis.incr(key)
                if used == 1:
                    await self._redis.expire(key, 2 * 24 * 3600)
                if used > self._max_per_day:
                    raise OlostepGateClosed("daily_cap")
        except OlostepGateClosed:
            raise
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)
        if self._pace is not None:
            try:
                await self._pace.acquire(remaining_seconds=self._pace_wait)
            except RateGateDenied:
                raise OlostepGateClosed("rate_limited") from None
            except RateGateError:
                logger.warning("olostep.pace_unavailable")

    async def rate_limited(self) -> None:
        """Olostep answered 429: every worker pauses briefly before the next call."""
        if self._pace is None:
            return
        try:
            await self._pace.cooldown()
        except Exception:
            logger.warning("olostep.pace_unavailable")

    async def _probe_is_taken(self) -> bool:
        # Only while failures are recorded and the breaker has just closed
        # again does this matter; the first caller wins the probe slot.
        fails = int(await self._redis.get(_FAILS) or 0)
        if fails < self._threshold:
            return False
        return not await self._redis.set(_PROBE, "1", nx=True, ex=self._cooldown)

    async def record_success(self) -> None:
        try:
            await self._redis.delete(_FAILS, _OPEN, _PROBE)
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)

    async def trip(self) -> None:
        """Open at once, for a failure retrying cannot fix (out of credits)."""
        try:
            await self._redis.set(_FAILS, str(self._threshold), ex=3600)
            await self._redis.set(_OPEN, "1", ex=self._cooldown)
            logger.warning("olostep.breaker_opened", extra={"extra_fields": {"reason": "tripped"}})
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)

    async def record_failure(self) -> None:
        try:
            fails = await self._redis.incr(_FAILS)
            await self._redis.expire(_FAILS, 3600)
            if fails >= self._threshold:
                await self._redis.set(_OPEN, "1", ex=self._cooldown)
                await self._redis.delete(_PROBE)
                logger.warning(
                    "olostep.breaker_opened",
                    extra={"extra_fields": {"failures": fails, "cooldown_s": self._cooldown}},
                )
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)


def olostep_gate(redis: Any) -> OlostepGate | None:
    """The shared gate from settings, or None when there is no Redis."""
    from app.core.settings import settings

    if redis is None:
        return None
    pace = RedisRateGate(
        redis,
        "olostep",
        RateGatePolicy(
            min_interval=timedelta(milliseconds=settings.olostep_min_interval_ms),
            max_wait=timedelta(seconds=settings.olostep_pace_max_wait_seconds),
            cooldown_after_rate_limited=timedelta(seconds=2),
        ),
        key_prefix="sourcing:olostep:rate",
    )
    return OlostepGate(
        redis,
        threshold=settings.olostep_breaker_threshold,
        cooldown_seconds=settings.olostep_breaker_cooldown_seconds,
        max_calls_per_day=settings.olostep_max_calls_per_day,
        pace=pace if settings.olostep_min_interval_ms > 0 else None,
        pace_max_wait_seconds=settings.olostep_pace_max_wait_seconds,
    )
