"""Client for Olostep's scrape and search APIs (the same two operations
inroad-api uses). It may contact exactly one host, the configured Olostep
API host, over https: the transport is HostContainedTransport over
SSRFSafeTransport, so the DNS/IP checks still apply and nothing else is
reachable through it. No redirects, no environment proxies, a capped
response size, and every attempt - retries included - is reserved against
the run's OlostepCallBudget before it is sent."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.core.olostep_gate import OlostepGate, OlostepGateClosed
from app.domain.olostep import (
    OlostepAuthError,
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepError,
    OlostepRejected,
    OlostepUnavailable,
    SearchHit,
)
from app.net.containment import HostContainedTransport

logger = logging.getLogger(__name__)
usage_logger = logging.getLogger("app.olostep.usage")

# 504 is not retried: Olostep answers it after its own ~30s upstream timeout
# ("retry later"), so an immediate retry waits another 30s and spends budget.
_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503})
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


# The longest wait a rate limit may ask for before the one retry.
_MAX_RATE_LIMIT_WAIT = 10.0


class _Retryable(Exception):
    def __init__(self, reason: str, after: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.after = after


def _retry_after(value: str | None) -> float | None:
    try:
        return min(max(float(value or ""), 0.0), _MAX_RATE_LIMIT_WAIT)
    except ValueError:
        return None


class OlostepClient:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        budget: OlostepCallBudget,
        timeout_seconds: float = 30.0,
        max_attempts: int = 2,
        gate: OlostepGate | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not api_key:
            raise OlostepAuthError("OLOSTEP_API_KEY is not set")
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname:
            raise OlostepRejected("Olostep base URL must be https")
        self._base_url = base_url.rstrip("/")
        self.host = parts.hostname
        self._api_key = api_key
        self._budget = budget
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._gate = gate
        self._http = httpx.AsyncClient(
            transport=transport or HostContainedTransport({self.host}),
            timeout=httpx.Timeout(timeout_seconds, connect=10.0),
            follow_redirects=False,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def scrape(self, url: str) -> str:
        """Rendered markdown of `url`."""
        body = await self._post("/scrapes", {"url_to_scrape": url, "formats": ["markdown"]})
        markdown = (body.get("result") or {}).get("markdown_content")
        if not isinstance(markdown, str) or not markdown.strip():
            raise OlostepRejected("scrape returned no markdown")
        return markdown

    async def search(self, query: str) -> list[SearchHit]:
        body = await self._post("/searches", {"query": query})
        result = body.get("result") or {}
        # `links` is the documented field. json_content is null on a normal
        # search (the result is hosted instead) and only inline with zero data
        # retention, so it is the fallback, not the source.
        links = result.get("links")
        if links is None:
            raw = result.get("json_content")
            if not raw:
                return []
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                raise OlostepRejected("search returned malformed JSON") from None
            links = parsed.get("links", []) if isinstance(parsed, dict) else []
        if not isinstance(links, list):
            return []
        return [
            SearchHit(
                url=link["url"],
                title=_text(link.get("title")),
                description=_text(link.get("description")),
            )
            for link in links
            if isinstance(link, dict) and isinstance(link.get("url"), str)
        ]

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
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
                    return await self._post_once(path, payload)
        except _Retryable as exc:
            raise OlostepUnavailable(exc.reason) from None
        raise AssertionError("unreachable")  # pragma: no cover

    async def _post_once(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._gate is not None:
            try:
                await self._gate.before_call()
            except OlostepGateClosed as closed:
                self._log(path.strip("/"), None, closed.reason)
                raise OlostepUnavailable(closed.reason) from None
        self._budget.reserve()  # before sending: a refused call costs nothing
        operation = path.strip("/")
        try:
            async with self._http.stream(
                "POST",
                f"{self._base_url}{path}",
                json=payload,
                headers={"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"},
            ) as response:
                status = response.status_code
                retry_header = response.headers.get("Retry-After")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_RESPONSE_BYTES:
                        raise OlostepRejected("response too large")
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
        if status == 429:
            # Too many calls at once, not an outage: it never trips the breaker.
            if self._gate is not None:
                await self._gate.rate_limited()
            raise _Retryable("http_429", after=_retry_after(retry_header) or 1.0)
        if status in _RETRYABLE_STATUSES:
            await self._failed()
            raise _Retryable(f"http_{status}")
        if status == 504:
            await self._failed()
            raise OlostepUnavailable("http_504")
        if status == 402:
            # Out of credits: every further call would fail the same way.
            if self._gate is not None:
                await self._gate.trip()
            raise OlostepUnavailable("http_402")
        if status in (401, 403):
            raise OlostepAuthError(f"http_{status}")
        if not 200 <= status < 300:
            raise OlostepRejected(f"http_{status}")
        try:
            body = json.loads(b"".join(chunks))
        except ValueError:
            raise OlostepRejected("response is not JSON") from None
        if not isinstance(body, dict):
            raise OlostepRejected("response is not a JSON object")
        if self._gate is not None:
            await self._gate.record_success()
        return body

    async def _failed(self) -> None:
        if self._gate is not None:
            await self._gate.record_failure()

    def _log(self, operation: str, status: int | None, error: str | None) -> None:
        # The key, the request and the response body are never logged.
        usage_logger.info(
            "olostep.call",
            extra={
                "extra_fields": {
                    "operation": operation,
                    "status_code": status,
                    "error": error,
                    "run_calls": self._budget.calls,
                    "run_max_calls": self._budget.max_calls,
                }
            },
        )


def _text(value: Any, limit: int = 500) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


__all__ = ["OlostepBudgetExceeded", "OlostepClient", "OlostepError"]
