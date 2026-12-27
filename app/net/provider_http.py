"""The one way a web provider client (Olostep, Firecrawl, Tavily, TinyFish,
Keenable) sends a request. It may contact exactly one host, the provider's configured API host,
over https: the transport is HostContainedTransport over SSRFSafeTransport, so
the DNS/IP checks still apply and nothing else is reachable through it. No
redirects, no environment proxies, a capped response size, and every attempt
(retries included) is reserved against the run's WebCallBudget before it is
sent. The key, the request and the response body are never logged."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection
from typing import Any
from urllib.parse import urlsplit

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.core.olostep_gate import OlostepGate, OlostepGateClosed
from app.domain.web_provider import (
    WebAuthError,
    WebCallBudget,
    WebOutOfCredits,
    WebRejected,
    WebUnavailable,
    key_id,
)
from app.net.containment import HostContainedTransport

usage_logger = logging.getLogger("app.web.usage")

# 504 is not retried: Olostep answers it after its own ~30s upstream timeout
# ("retry later"), so an immediate retry waits another 30s and spends budget.
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 529})
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# The longest wait a rate limit may ask for before the one retry.
MAX_RATE_LIMIT_WAIT = 10.0


class _Retryable(Exception):
    def __init__(self, reason: str, after: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.after = after


def _seconds(value: str | None) -> float | None:
    """Retry-After in seconds; None when absent or a date."""
    try:
        return max(float(value or ""), 0.0)
    except ValueError:
        return None


def _retry_after(value: str | None) -> float | None:
    seconds = _seconds(value)
    return None if seconds is None else min(seconds, MAX_RATE_LIMIT_WAIT)


def _json_object(raw: bytes) -> dict[str, Any]:
    """An error body, or nothing when it is not a JSON object."""
    try:
        body = json.loads(raw)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


class ProviderHttp:
    def __init__(
        self,
        *,
        provider: str,
        api_key: str,
        base_url: str,
        budget: WebCallBudget,
        timeout_seconds: float = 30.0,
        max_attempts: int = 2,
        gate: OlostepGate | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        out_of_credits: Collection[int] = (402,),
        auth_errors: Collection[int] = (401, 403),
        key_header: str | None = None,
        spent_rate_limit: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        if not api_key:
            raise WebAuthError(f"{provider} has no API key")
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname:
            raise WebRejected(f"{provider} base URL must be https")
        self.provider = provider
        self.host = parts.hostname
        self.key_id = key_id(api_key)
        self._base_url = base_url.rstrip("/")
        # Most providers take a Bearer token; some name their own header.
        self._auth = {key_header: api_key} if key_header else {"Authorization": f"Bearer {api_key}"}
        # Says whether a 429 means this key's allowance is used up, not "slow down".
        self._spent_rate_limit = spent_rate_limit
        self._budget = budget
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._gate = gate
        self._out_of_credits = frozenset(out_of_credits)
        self._auth_errors = frozenset(auth_errors)
        self._http = httpx.AsyncClient(
            transport=transport or HostContainedTransport({self.host}),
            timeout=httpx.Timeout(timeout_seconds, connect=10.0),
            follow_redirects=False,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def post(
        self, path: str, payload: dict[str, Any], *, operation: str | None = None
    ) -> dict[str, Any]:
        return await self._request("POST", operation or path.strip("/"), path, payload=payload)

    async def get(self, path: str, params: dict[str, str], *, operation: str) -> dict[str, Any]:
        return await self._request("GET", operation, path, params=params)

    async def _request(
        self,
        method: str,
        operation: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        backoff = wait_exponential(multiplier=1.0, max=8.0)

        def wait(state: Any) -> float:
            # A rate limit says how long to wait; anything else backs off.
            exc = state.outcome.exception() if state.outcome else None
            after = getattr(exc, "after", None)
            return float(after) if after is not None else float(backoff(state))

        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._max_attempts),
            wait=wait,
            retry=retry_if_exception_type(_Retryable),
            sleep=self._sleep,
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    return await self._once(method, operation, path, payload, params)
        except _Retryable as exc:
            raise WebUnavailable(exc.reason) from None
        raise AssertionError("unreachable")  # pragma: no cover

    async def _once(
        self,
        method: str,
        operation: str,
        path: str,
        payload: dict[str, Any] | None,
        params: dict[str, str] | None,
    ) -> dict[str, Any]:
        if self._gate is None:
            return await self._send(method, operation, path, payload, params)
        try:
            lease = await self._gate.before_call()
        except OlostepGateClosed as closed:
            self._log(operation, None, closed.reason)
            raise WebUnavailable(closed.reason) from None
        try:
            return await self._send(method, operation, path, payload, params)
        finally:
            await self._gate.release(lease)

    async def _send(
        self,
        method: str,
        operation: str,
        path: str,
        payload: dict[str, Any] | None,
        params: dict[str, str] | None,
    ) -> dict[str, Any]:
        self._budget.reserve()  # before sending: a refused call costs nothing
        try:
            async with self._http.stream(
                method,
                f"{self._base_url}{path}",
                json=payload,
                params=params,
                headers={**self._auth, "Accept": "application/json"},
            ) as response:
                status = response.status_code
                retry_header = response.headers.get("Retry-After")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise WebRejected("response too large")
                    chunks.append(chunk)
        except httpx.TimeoutException:
            # A slow page is not an outage: it must not shut searches off for every caller.
            self._log(operation, None, "timeout")
            raise _Retryable("timeout") from None
        except httpx.TransportError as exc:
            self._log(operation, None, type(exc).__name__)
            await self._failed()
            raise _Retryable(type(exc).__name__) from None

        self._log(operation, status, None)
        if status in self._out_of_credits:
            # This key is spent; the pool sets it aside and tries the next
            # one. The provider itself is fine, so the breaker stays closed.
            raise WebOutOfCredits(f"http_{status}")
        if status == 429:
            spent = self._spent_rate_limit
            if spent is not None and spent(_json_object(b"".join(chunks))):
                raise WebOutOfCredits("allowance_used")
            # Too many calls at once, not an outage: it never trips the breaker.
            if self._gate is not None:
                await self._gate.rate_limited(_seconds(retry_header))
            raise _Retryable("http_429", after=_retry_after(retry_header) or 1.0)
        if status in RETRYABLE_STATUSES:
            await self._failed()
            raise _Retryable(f"http_{status}")
        if status == 504:
            await self._failed()
            raise WebUnavailable("http_504")
        if status in self._auth_errors:
            raise WebAuthError(f"http_{status}")
        if not 200 <= status < 300:
            raise WebRejected(f"http_{status}")
        try:
            body = json.loads(b"".join(chunks))
        except ValueError:
            raise WebRejected("response is not JSON") from None
        if not isinstance(body, dict):
            raise WebRejected("response is not a JSON object")
        if self._gate is not None:
            await self._gate.record_success()
        return body

    async def _failed(self) -> None:
        if self._gate is not None:
            await self._gate.record_failure()

    def _log(self, operation: str, status: int | None, error: str | None) -> None:
        usage_logger.info(
            "web.call",
            extra={
                "extra_fields": {
                    "provider": self.provider,
                    "key": self.key_id,
                    "operation": operation,
                    "status_code": status,
                    "error": error,
                    "run_calls": self._budget.calls,
                    "run_max_calls": self._budget.max_calls,
                }
            },
        )


def text(value: Any, limit: int = 500) -> str | None:
    """A provider's title or snippet, trimmed; None when it is not text."""
    return value[:limit] if isinstance(value, str) and value.strip() else None
