"""Confines one research run to its approved host(s), at the transport.

Every request the run makes goes through here - discovery, robots, sitemaps,
crawl, and every redirect hop, which SafeFetcher sends as a request of its
own. A request for any other host, or a non-http(s) scheme or non-default
port, is refused before a connection is attempted. Everything allowed goes
on to SSRFSafeTransport, so the DNS/IP checks still apply to every
connection: this narrows them, never replaces them."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable

import httpx

from app.net.transport import SSRFSafeTransport

logger = logging.getLogger(__name__)

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _host(value: str) -> str:
    return value.strip().lower().rstrip(".")


class HostContainedTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        allowed_hosts: Iterable[str],
        *,
        inner_factory: Callable[[], httpx.AsyncBaseTransport] = SSRFSafeTransport,
    ) -> None:
        self.allowed_hosts = frozenset(_host(host) for host in allowed_hosts)
        if not self.allowed_hosts or "" in self.allowed_hosts:
            raise ValueError("at least one non-empty host is required")
        self._inner_factory = inner_factory
        self._inner: httpx.AsyncBaseTransport | None = None
        # The run's audit trail: (host, path) for every request sent or refused.
        self.sent: list[tuple[str, str]] = []
        self.refused: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        host = _host(url.host or "")
        port_ok = url.port is None or url.port == _DEFAULT_PORTS.get(url.scheme)
        if host not in self.allowed_hosts or url.scheme not in _DEFAULT_PORTS or not port_ok:
            self.refused.append((host, url.path))
            logger.warning(
                "net.request_refused",
                extra={"extra_fields": {"host": host, "scheme": url.scheme, "port": url.port}},
            )
            # "unsafe" makes SafeFetcher report UNSAFE_URL, and it is not retried.
            raise httpx.ConnectError(
                f"unsafe destination: {host!r} is outside the run's approved hosts",
                request=request,
            )
        self.sent.append((host, url.path))
        logger.info("net.request", extra={"extra_fields": {"host": host, "path": url.path}})
        # Each fetcher closes its client, and with it this transport, when it
        # is done; the run's next stage gets a fresh inner pool.
        if self._inner is None:
            self._inner = self._inner_factory()
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        if self._inner is not None:
            inner, self._inner = self._inner, None
            await inner.aclose()
