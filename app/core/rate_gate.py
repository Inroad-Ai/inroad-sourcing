"""Cross-worker pacing for rate-limited signal providers (PR #7 Stage 4,
docs/signals/DESIGN.md section 14).

One Redis key pair per provider, decided by one Lua script, so reading the
state, deciding and reserving is a single atomic step for every worker:

- the clock is Redis' own `TIME`, never a worker's;
- a cooldown (set after the provider answers 429) denies every caller until
  it ends;
- otherwise the next free slot is max(now, next_free); if waiting for it
  would exceed `max_wait` the caller is denied without reserving, else the
  slot is reserved and next_free moves one `min_interval` on.

The arithmetic is app/domain/signal_policy.decide_rate_gate, which the
script mirrors (a test runs both against the same cases).

Fail closed: Redis unreachable, slow, erroring, returning something
unexpected, or holding corrupt state -> RateGateUnavailable, and the caller
does not send. A reserved slot is never released: a cancelled or failed
caller wastes it, which only slows the next caller; releasing could let two
through together. The gate paces requests; it does not schedule them."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from app.domain.signal_policy import RateGatePolicy
from app.domain.signals import SignalFailureCode, SignalProvider

logger = logging.getLogger(__name__)

# KEYS[1] next_free (ms), KEYS[2] cooldown_until (ms)
# ARGV[1] min_interval_ms, ARGV[2] max_wait_ms, ARGV[3] idle_ttl_ms
# Returns {allowed (0/1), wait_ms, retry_after_ms}.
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
  return {0, 0, cooldown_until - now}
end
local next_free = read_ms(KEYS[1])
if type(next_free) == 'table' then return next_free end
local slot = math.max(now, next_free)
local wait = slot - now
if wait > tonumber(ARGV[2]) then
  return {0, wait, 0}
end
local reserved_until = slot + tonumber(ARGV[1])
redis.call('SET', KEYS[1], reserved_until, 'PX', (reserved_until - now) + tonumber(ARGV[3]))
return {1, wait, 0}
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
    """A slot was reserved but starts after the caller's deadline; the
    caller must not send (and the slot is spent)."""

    code = SignalFailureCode.DEADLINE_EXCEEDED


@dataclass(frozen=True)
class GateReservation:
    wait_ms: int


class RateGate(Protocol):
    async def acquire(self, *, remaining_seconds: float) -> None:
        """Return when the caller may send exactly one request; raise a
        RateGateError otherwise."""
        ...

    async def cooldown(self) -> None:
        """The provider answered 429: stop every worker for a while."""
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

    async def reserve(self) -> GateReservation:
        reply = await self._eval(
            RESERVE_SCRIPT,
            [self.next_free_key, self.cooldown_key],
            [
                _ms(self._policy.min_interval),
                _ms(self._policy.max_wait),
                _IDLE_TTL_MS,
            ],
        )
        try:
            allowed, wait_ms, retry_after_ms = (int(value) for value in reply)
        except (TypeError, ValueError) as exc:
            logger.warning("signals.rate_gate.bad_reply")
            raise RateGateUnavailable("unexpected rate gate reply") from exc
        if allowed == 1 and wait_ms >= 0:
            return GateReservation(wait_ms=wait_ms)
        if allowed == 0:
            raise RateGateDenied(wait_ms=wait_ms, retry_after_ms=retry_after_ms)
        raise RateGateUnavailable("unexpected rate gate reply")

    async def acquire(self, *, remaining_seconds: float) -> None:
        reservation = await self.reserve()
        wait = reservation.wait_ms / 1000
        if wait > remaining_seconds:
            raise RateGateDeadline("the reserved slot starts after the deadline")
        if wait > 0:
            await asyncio.sleep(wait)  # cancellation propagates; the slot stays spent

    async def cooldown(self) -> None:
        await self._eval(
            COOLDOWN_SCRIPT,
            [self.cooldown_key],
            [_ms(self._policy.cooldown_after_rate_limited)],
        )

    async def _eval(self, script: str, keys: list[str], args: list[int]) -> Any:
        try:
            return await asyncio.wait_for(
                self._redis.eval(script, len(keys), *keys, *args), timeout=self._timeout
            )
        except Exception as exc:  # unreachable, timeout, script error, ...: fail closed
            logger.warning(
                "signals.rate_gate.unavailable",
                extra={"extra_fields": {"error_class": type(exc).__name__}},
            )
            raise RateGateUnavailable("rate gate unavailable") from exc


def _ms(value: Any) -> int:
    return int(value.total_seconds() * 1000)
