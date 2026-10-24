"""Per-caller request quotas (PR #8 Stage 5, gate P4's quota half).

Keyed by the *authenticated* calling service (app/core/service_auth),
never by IP or anything the request claims about itself, so it only ever
runs after authentication. One fixed window per (bucket, service) in Redis,
counted and expired by one Lua script, so concurrent API processes share
the count and a window can never lose its expiry.

Fail closed: Redis unreachable, slow, erroring or replying oddly ->
QuotaUnavailableError, and the request is refused (503). A request that
was refused for quota still counted - retrying hard does not help."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

logger = logging.getLogger(__name__)

# KEYS[1] the window counter; ARGV[1] window_ms. Returns {count, ttl_ms}.
# A key without a TTL (left by anything but this script) gets one, so a
# stuck counter cannot refuse a caller forever.
QUOTA_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
local ttl = redis.call('PTTL', KEYS[1])
if count == 1 or ttl < 0 then
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[1]))
  ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""


@dataclass(frozen=True)
class QuotaLimit:
    bucket: str
    limit: int
    window: timedelta

    def __post_init__(self) -> None:
        if self.limit < 1 or self.window <= timedelta(0):
            raise ValueError("a quota needs a positive limit and window")


class QuotaError(Exception):
    pass


class QuotaUnavailableError(QuotaError):
    """No trustworthy answer from Redis: refuse."""


class QuotaExceededError(QuotaError):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("quota exceeded")
        self.retry_after_seconds = retry_after_seconds


class CallerQuota:
    def __init__(
        self,
        redis: Any,
        *,
        timeout_seconds: float = 1.0,
        key_prefix: str = "sourcing:people:quota",
    ) -> None:
        self._redis = redis
        self._timeout = timeout_seconds
        self._prefix = key_prefix

    def key(self, limit: QuotaLimit, service: str) -> str:
        return f"{self._prefix}:{limit.bucket}:{service}"

    async def consume(self, limit: QuotaLimit, service: str) -> int:
        """Count one request; return how many remain in the window, or raise."""
        window_ms = int(limit.window.total_seconds() * 1000)
        try:
            reply = await asyncio.wait_for(
                self._redis.eval(QUOTA_SCRIPT, 1, self.key(limit, service), window_ms),
                timeout=self._timeout,
            )
            count, ttl_ms = (int(value) for value in reply)
        except Exception as exc:  # unreachable, timeout, script error, odd reply
            logger.warning(
                "people.quota.unavailable",
                extra={"extra_fields": {"error_class": type(exc).__name__}},
            )
            raise QuotaUnavailableError("quota backend unavailable") from None
        if count < 1 or ttl_ms < 0:
            raise QuotaUnavailableError("unexpected quota reply")
        if count > limit.limit:
            raise QuotaExceededError(retry_after_seconds=max(1, -(-ttl_ms // 1000)))
        return limit.limit - count
