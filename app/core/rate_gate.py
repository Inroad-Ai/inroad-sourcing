"""Cross-worker pacing for rate-limited signal providers.

One Redis key pair per provider, decided by one Lua script, so reading the
state, deciding and reserving is a single atomic step for every worker:

- the clock is Redis' own `TIME`, never a worker's;
- a cooldown (set after the provider answers 429) denies every caller until
  it ends;
- otherwise the next free slot is max(now, next_free), and with a minute
  budget of N no earlier than a minute after the Nth most recent slot (a
  short list of recent slots); if waiting for it would exceed `max_wait`
  the caller is denied without reserving, and if it would start after the
  caller's own deadline the caller is refused without reserving; else the
  slot is reserved and next_free moves one `min_interval` on.

The arithmetic is app/domain/signal_policy.decide_rate_gate, which the
script mirrors (a test runs both against the same cases).

Fail closed: Redis unreachable, slow, erroring, returning something
unexpected, or holding corrupt state -> RateGateUnavailable, and the caller
does not send. A reserved slot's spacing is never released: releasing it
could let two through together. Its place in the minute budget is given back
when the caller is cancelled before its turn, since that call never went out
and would otherwise count for a minute. The gate paces requests; it does not
schedule them.

RedisInFlightLimit is the other half: at most N requests open at once,
across every worker, each held under a lease that ends on its own if a
worker dies mid-call."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from app.domain.signal_policy import RATE_GATE_WINDOW_MS, RateGatePolicy
from app.domain.signals import SignalFailureCode, SignalProvider

logger = logging.getLogger(__name__)

# KEYS[1] next_free (ms), KEYS[2] cooldown_until (ms), KEYS[3] recent slots (list)
# ARGV[1] min_interval_ms, ARGV[2] max_wait_ms, ARGV[3] idle_ttl_ms,
# ARGV[4] max_per_window (0 = none), ARGV[5] window_ms,
# ARGV[6] the caller's deadline as ms from now (-1 = none)
# Returns {allowed (0 denied, 1 reserved, 2 past the deadline), wait_ms, retry_after_ms,
# the reserved slot (ms; 0 when nothing was reserved)}.
RESERVE_SCRIPT = """
local function read_ms(key)
  local raw = redis.call('GET', key)
  if not raw then return 0 end
  local value = tonumber(raw)
  if not value then return redis.error_reply('corrupt rate gate state') end
  return value
end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cooldown_until = read_ms(KEYS[2])
if type(cooldown_until) == 'table' then return cooldown_until end
if now < cooldown_until then
  return {0, 0, cooldown_until - now, 0}
end
local next_free = read_ms(KEYS[1])
if type(next_free) == 'table' then return next_free end
local slot = math.max(now, next_free)
local budget = tonumber(ARGV[4] or '0') or 0
local window = tonumber(ARGV[5] or '0') or 0
if budget > 0 and redis.call('LLEN', KEYS[3]) >= budget then
  local nth = tonumber(redis.call('LINDEX', KEYS[3], -budget))
  if not nth then return redis.error_reply('corrupt rate gate state') end
  slot = math.max(slot, nth + window)
end
local wait = slot - now
if wait > tonumber(ARGV[2]) then
  return {0, wait, 0, 0}
end
local deadline = tonumber(ARGV[6] or '-1') or -1
if deadline >= 0 and wait > deadline then
  return {2, wait, 0, 0}
end
local reserved_until = slot + tonumber(ARGV[1])
redis.call('SET', KEYS[1], reserved_until, 'PX', (reserved_until - now) + tonumber(ARGV[3]))
if budget > 0 then
  redis.call('RPUSH', KEYS[3], slot)
  redis.call('LTRIM', KEYS[3], -budget, -1)
  redis.call('PEXPIRE', KEYS[3], (slot - now) + window + tonumber(ARGV[3]))
end
return {1, wait, 0, slot}
"""

# KEYS[1] cooldown_until (ms); ARGV[1] cooldown_ms. Only ever extends.
COOLDOWN_SCRIPT = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local until_ms = now + tonumber(ARGV[1])
local current = tonumber(redis.call('GET', KEYS[1]) or '0') or 0
if until_ms > current then
  redis.call('SET', KEYS[1], until_ms, 'PX', tonumber(ARGV[1]))
  return until_ms
end
return current
"""

# KEYS[1] leases (sorted set: lease id -> ends at ms)
# ARGV[1] max_in_flight, ARGV[2] lease_ms, ARGV[3] lease id. Returns 1 when taken.
TAKE_LEASE_SCRIPT = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
  return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
return 1
"""

# Keys outlive their last use by this long, then disappear on their own.
_IDLE_TTL_MS = 60_000


class RateGateError(Exception):
    code: SignalFailureCode = SignalFailureCode.RATE_GATE_UNAVAILABLE


class RateGateUnavailable(RateGateError):
    """Redis could not give a trustworthy answer: do not send."""

    code = SignalFailureCode.RATE_GATE_UNAVAILABLE


class RateGateDenied(RateGateError):
    """Cooling down after a 429, or the queue is longer than max_wait."""

    code = SignalFailureCode.RATE_LIMITED

    def __init__(self, *, wait_ms: int, retry_after_ms: int) -> None:
        super().__init__("rate limited")
        self.wait_ms = wait_ms
        self.retry_after_ms = retry_after_ms


class RateGateDeadline(RateGateError):
    """The next slot starts after the caller's deadline; the caller must not
    send. Nothing was reserved, so later callers are not pushed back."""

    code = SignalFailureCode.DEADLINE_EXCEEDED


@dataclass(frozen=True)
class GateReservation:
    wait_ms: int
    # The slot booked in the minute budget's recent list (Redis ms).
    slot_ms: int = 0


class RateGate(Protocol):
    async def acquire(self, *, remaining_seconds: float) -> None:
        """Return when the caller may send exactly one request; raise a
        RateGateError otherwise."""
        ...

    async def cooldown(self, duration: timedelta | None = None) -> None:
        """The provider answered 429: stop every worker for a while (the
        policy's cooldown unless `duration` says otherwise)."""
        ...


class RedisRateGate:
    def __init__(
        self,
        redis: Any,
        provider: SignalProvider | str,
        policy: RateGatePolicy,
        *,
        timeout_seconds: float = 2.0,
        key_prefix: str = "sourcing:signals:rate",
    ) -> None:
        self._redis = redis
        self._policy = policy
        self._timeout = timeout_seconds
        name = provider if isinstance(provider, str) else provider.value
        self.next_free_key = f"{key_prefix}:{name}:next_free"
        self.cooldown_key = f"{key_prefix}:{name}:cooldown_until"
        self.recent_key = f"{key_prefix}:{name}:recent"

    async def reserve(self, *, within_seconds: float | None = None) -> GateReservation:
        """Reserve the next slot. With `within_seconds`, a slot starting later
        than that is refused (RateGateDeadline) without being reserved."""
        deadline_ms = -1 if within_seconds is None else max(0, int(within_seconds * 1000))
        reply = await self._eval(
            RESERVE_SCRIPT,
            [self.next_free_key, self.cooldown_key, self.recent_key],
            [
                _ms(self._policy.min_interval),
                _ms(self._policy.max_wait),
                _IDLE_TTL_MS,
                self._policy.max_per_minute,
                RATE_GATE_WINDOW_MS,
                deadline_ms,
            ],
        )
        try:
            allowed, wait_ms, retry_after_ms, slot_ms = (int(value) for value in reply)
        except (TypeError, ValueError) as exc:
            logger.warning("signals.rate_gate.bad_reply")
            raise RateGateUnavailable("unexpected rate gate reply") from exc
        if allowed == 1 and wait_ms >= 0:
            return GateReservation(wait_ms=wait_ms, slot_ms=slot_ms)
        if allowed == 0:
            raise RateGateDenied(wait_ms=wait_ms, retry_after_ms=retry_after_ms)
        if allowed == 2:
            raise RateGateDeadline("the next slot starts after the deadline")
        raise RateGateUnavailable("unexpected rate gate reply")

    async def acquire(self, *, remaining_seconds: float) -> None:
        # The script refuses a slot past the deadline before reserving it: a
        # reserved slot the caller then gives up would still count for a
        # minute and push every later caller back.
        reservation = await self.reserve(within_seconds=remaining_seconds)
        wait = reservation.wait_ms / 1000
        if wait > remaining_seconds:  # rounding to whole ms only
            raise RateGateDeadline("the reserved slot starts after the deadline")
        if wait <= 0:
            return
        try:
            await asyncio.sleep(wait)
        except BaseException:
            # Cancelled before its turn: the call never goes out, so it must
            # not hold a place in the minute budget. The spacing stays spent.
            await self._unbook(reservation)
            raise

    async def _unbook(self, reservation: GateReservation) -> None:
        """Best effort; shielded so a cancel does not stop it half way."""
        if self._policy.max_per_minute <= 0 or reservation.slot_ms <= 0:
            return
        try:
            await asyncio.shield(
                asyncio.wait_for(
                    self._redis.lrem(self.recent_key, -1, reservation.slot_ms),
                    timeout=self._timeout,
                )
            )
        except Exception:  # the slot then counts until it is a minute old
            logger.warning("signals.rate_gate.release_failed")

    async def cooldown(self, duration: timedelta | None = None) -> None:
        length = duration if duration is not None else self._policy.cooldown_after_rate_limited
        await _eval(self._redis, self._timeout, COOLDOWN_SCRIPT, [self.cooldown_key], [_ms(length)])

    async def _eval(self, script: str, keys: list[str], args: list[int]) -> Any:
        return await _eval(self._redis, self._timeout, script, keys, args)


class RedisInFlightLimit:
    """At most `max_in_flight` requests open at once for one provider, across
    every worker. Each open request holds a lease that ends after `lease`
    even if its worker dies, so a crash cannot leak a place for good."""

    def __init__(
        self,
        redis: Any,
        name: str,
        *,
        max_in_flight: int,
        lease: timedelta,
        poll_seconds: float = 0.15,
        timeout_seconds: float = 2.0,
        key_prefix: str = "sourcing:signals:rate",
    ) -> None:
        if max_in_flight < 1:
            raise ValueError("max_in_flight must be positive")
        self._redis = redis
        self._max = max_in_flight
        self._lease_ms = _ms(lease)
        self._poll = poll_seconds
        self._timeout = timeout_seconds
        self.key = f"{key_prefix}:{name}:in_flight"

    async def acquire(self, *, remaining_seconds: float) -> str:
        """The lease id to release once the request is answered. Raises
        RateGateDenied when no place frees up in time."""
        lease_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        deadline = loop.time() + remaining_seconds
        try:
            while True:
                taken = await _eval(
                    self._redis,
                    self._timeout,
                    TAKE_LEASE_SCRIPT,
                    [self.key],
                    [self._max, self._lease_ms, lease_id],
                )
                if taken == 1:
                    return lease_id
                if taken != 0:
                    raise RateGateUnavailable("unexpected in-flight reply")
                left = deadline - loop.time()
                if left <= 0:
                    raise RateGateDenied(wait_ms=0, retry_after_ms=0)
                await asyncio.sleep(min(self._poll, left))
        except BaseException:
            # Redis may have taken the place before the reply was lost (a
            # timeout or a cancel mid-call); the caller never sees the id, so
            # give it back now instead of holding it until the lease ends.
            await self._forget(lease_id)
            raise

    async def _forget(self, lease_id: str) -> None:
        """Best effort; shielded so a cancel does not stop it half way."""
        try:
            await asyncio.shield(
                asyncio.wait_for(self._redis.zrem(self.key, lease_id), timeout=self._timeout)
            )
        except Exception:  # the lease then ends on its own
            logger.warning("signals.rate_gate.release_failed")

    async def release(self, lease_id: str) -> None:
        try:
            await asyncio.wait_for(self._redis.zrem(self.key, lease_id), timeout=self._timeout)
        except Exception as exc:  # the lease then ends on its own
            raise RateGateUnavailable("rate gate unavailable") from exc


async def _eval(
    redis: Any, timeout: float, script: str, keys: list[str], args: Sequence[int | str]
) -> Any:
    try:
        return await asyncio.wait_for(redis.eval(script, len(keys), *keys, *args), timeout=timeout)
    except Exception as exc:  # unreachable, timeout, script error, ...: fail closed
        logger.warning(
            "signals.rate_gate.unavailable",
            extra={"extra_fields": {"error_class": type(exc).__name__}},
        )
        raise RateGateUnavailable("rate gate unavailable") from exc


def _ms(value: Any) -> int:
    return int(value.total_seconds() * 1000)
