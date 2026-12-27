"""Shared Olostep protection, kept in Redis so every worker sees the same
state: a circuit breaker and a daily call cap.

Breaker: after `threshold` consecutive failures (timeouts, 5xx, 504) it opens
and refuses calls for `cooldown_seconds`, so a day Olostep is down costs
research one quick refusal per call instead of a 30s wait each. When the
cooldown ends one probe call is let through; a success closes it, a failure
re-opens it.

Daily cap: one counter per UTC day. 0 means no cap. Once reached, calls are
refused until tomorrow.

Pacing: a cap on calls open at once, then a turn from the shared pacer
(spacing plus a per-minute budget). Both are per provider, since each
account has its own rate limit. After a 429 every call waits out the
cooldown when it ends within the max wait. A call that cannot get both
within the max wait is refused as rate_limited.

Redis trouble never blocks research: with no answer from Redis the gate lets
the call through (the per-run budget still applies) and logs once per call."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.rate_gate import (
    RateGateDeadline,
    RateGateDenied,
    RateGateError,
    RedisInFlightLimit,
    RedisRateGate,
)
from app.domain.signal_policy import RateGatePolicy

logger = logging.getLogger(__name__)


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
        provider: str = "olostep",
        in_flight: Any = None,
    ) -> None:
        self._redis = redis
        # One breaker and one daily counter per provider: Firecrawl being down
        # says nothing about Olostep. Olostep keeps its original key names.
        self.provider = provider
        self._fails = f"{provider}:breaker:fails"
        self._open = f"{provider}:breaker:open"
        self._probe = f"{provider}:breaker:probe"
        # Spaces calls across every worker: the account's rate limit is shared.
        self._pace = pace
        self._in_flight = in_flight
        self._pace_wait = pace_max_wait_seconds
        self._threshold = threshold
        self._cooldown = cooldown_seconds
        self._max_per_day = max_calls_per_day

    async def before_call(self) -> str | None:
        """Raises OlostepGateClosed to refuse the call. Returns a lease to
        hand to release() once the call is answered (None: nothing held)."""
        try:
            if await self._redis.exists(self._open):
                raise OlostepGateClosed("breaker_open")
            if await self._redis.exists(self._fails) and await self._probe_is_taken():
                raise OlostepGateClosed("breaker_open")
            if self._max_per_day > 0:
                key = f"{self.provider}:day:{datetime.now(UTC):%Y%m%d}"
                used = await self._redis.incr(key)
                if used == 1:
                    await self._redis.expire(key, 2 * 24 * 3600)
                if used > self._max_per_day:
                    raise OlostepGateClosed("daily_cap")
        except OlostepGateClosed:
            raise
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._pace_wait
        lease = None
        if self._in_flight is not None:
            try:
                lease = await self._in_flight.acquire(remaining_seconds=self._pace_wait)
            except RateGateDenied:
                raise OlostepGateClosed("rate_limited") from None
            except RateGateError:
                logger.warning("olostep.pace_unavailable")
        if self._pace is not None:
            try:
                await self._take_turn(deadline)
            except (RateGateDenied, RateGateDeadline):
                # Deadline: the turn would start after the time left from
                # waiting for a place; going now would skip the queue. The
                # pacer refuses it before booking, so no slot is wasted.
                await self.release(lease)
                raise OlostepGateClosed("rate_limited") from None
            except RateGateError:
                logger.warning("olostep.pace_unavailable")
            except BaseException:
                await self.release(lease)
                raise
        return lease

    async def _take_turn(self, deadline: float) -> None:
        """A turn from the pacer. During a cooldown after a 429 the call waits
        it out when it ends before the deadline, then asks again (still under
        the minute budget); it is refused only when the wait would be longer."""
        loop = asyncio.get_running_loop()
        while True:
            left = max(0.0, deadline - loop.time())
            try:
                await self._pace.acquire(remaining_seconds=left)
                return
            except RateGateDenied as denied:
                cooling = denied.retry_after_ms / 1000
                if denied.retry_after_ms <= 0 or cooling >= left:
                    raise
                await asyncio.sleep(cooling)

    async def release(self, lease: str | None) -> None:
        """The call before_call let through is answered: free its place."""
        if lease is None or self._in_flight is None:
            return
        try:
            await self._in_flight.release(lease)
        except Exception:
            logger.warning("olostep.pace_unavailable")

    async def is_open(self) -> bool | None:
        """Whether the breaker refuses calls now; None when Redis cannot say."""
        try:
            return bool(await self._redis.exists(self._open))
        except Exception:  # noqa: BLE001 - shown as unknown in the status view
            return None

    async def rate_limited(self, retry_after_seconds: float | None = None) -> None:
        """Olostep answered 429: every worker pauses before the next call, as
        long as its Retry-After asks (1 s to a minute) or else the set cooldown."""
        if self._pace is None:
            return
        duration = None
        if retry_after_seconds is not None:
            duration = timedelta(seconds=min(max(retry_after_seconds, 1.0), 60.0))
        try:
            await self._pace.cooldown(duration)
        except Exception:
            logger.warning("olostep.pace_unavailable")

    async def _probe_is_taken(self) -> bool:
        # Only while failures are recorded and the breaker has just closed
        # again does this matter; the first caller wins the probe slot.
        fails = int(await self._redis.get(self._fails) or 0)
        if fails < self._threshold:
            return False
        return not await self._redis.set(self._probe, "1", nx=True, ex=self._cooldown)

    async def record_success(self) -> None:
        try:
            await self._redis.delete(self._fails, self._open, self._probe)
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)

    async def trip(self) -> None:
        """Open at once, for a failure retrying cannot fix (out of credits)."""
        try:
            await self._redis.set(self._fails, str(self._threshold), ex=3600)
            await self._redis.set(self._open, "1", ex=self._cooldown)
            logger.warning(
                "olostep.breaker_opened",
                extra={"extra_fields": {"provider": self.provider, "reason": "tripped"}},
            )
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)

    async def record_failure(self) -> None:
        try:
            fails = await self._redis.incr(self._fails)
            await self._redis.expire(self._fails, 3600)
            if fails >= self._threshold:
                await self._redis.set(self._open, "1", ex=self._cooldown)
                await self._redis.delete(self._probe)
                logger.warning(
                    "olostep.breaker_opened",
                    extra={
                        "extra_fields": {
                            "provider": self.provider,
                            "failures": fails,
                            "cooldown_s": self._cooldown,
                        }
                    },
                )
        except Exception:
            logger.warning("olostep.gate_unavailable", exc_info=True)


def olostep_gate(redis: Any) -> OlostepGate | None:
    """Olostep's shared gate from settings, or None when there is no Redis."""
    return provider_gate(redis, "olostep")


def provider_gate(redis: Any, provider: str) -> OlostepGate | None:
    """One provider's shared gate from settings, or None when there is no Redis.
    Breaker settings are shared; pacing and the daily cap are per provider,
    because each account has its own rate limit and bill."""
    from app.core.settings import settings, web_provider_limits

    if redis is None:
        return None
    limits = web_provider_limits(provider)
    max_wait = limits.pace_max_wait_seconds or settings.olostep_pace_max_wait_seconds
    prefix = f"sourcing:{provider}:rate"
    pace = None
    if limits.min_interval_ms > 0 or limits.max_calls_per_minute > 0:
        pace = RedisRateGate(
            redis,
            provider,
            RateGatePolicy(
                # The policy needs some spacing; 1 ms is none in practice.
                min_interval=timedelta(milliseconds=max(limits.min_interval_ms, 1)),
                max_wait=timedelta(seconds=max_wait),
                cooldown_after_rate_limited=timedelta(seconds=limits.rate_limited_cooldown_seconds),
                max_per_minute=limits.max_calls_per_minute,
            ),
            key_prefix=prefix,
        )
    in_flight = None
    if limits.max_in_flight > 0:
        in_flight = RedisInFlightLimit(
            redis,
            provider,
            max_in_flight=limits.max_in_flight,
            # Covers the wait for a turn plus the slowest answer, so a live
            # call never loses its place; a dead worker's place frees after it.
            lease=timedelta(seconds=max_wait + settings.olostep_timeout_seconds + 15),
            key_prefix=prefix,
        )
    return OlostepGate(
        redis,
        threshold=settings.olostep_breaker_threshold,
        cooldown_seconds=settings.olostep_breaker_cooldown_seconds,
        max_calls_per_day=limits.max_calls_per_day,
        pace=pace,
        pace_max_wait_seconds=max_wait,
        provider=provider,
        in_flight=in_flight,
    )
