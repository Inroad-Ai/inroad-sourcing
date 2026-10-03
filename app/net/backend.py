"""A NetworkBackend that resolves and SSRF-validates the host itself before
connecting, instead of letting anyio/the OS resolver connect to whatever a
hostname happens to resolve to at connect time.

Built on httpcore's public, documented extension point
(httpcore.AsyncNetworkBackend / ConnectionPool(network_backend=...)) rather
than a custom AsyncBaseTransport. connect_tcp and start_tls are separate
calls in httpcore's connection logic (confirmed by reading
httpcore._backends.anyio and httpcore._async.connection): start_tls always
receives the original hostname for SNI/certificate verification, completely
independent of which IP connect_tcp actually dialed. That split is what
lets this backend pin the TCP connection to a validated IP without
touching TLS verification at all - no cert checks are weakened, nothing
about the handshake changes."""

from __future__ import annotations

import typing

import anyio
from httpcore import ConnectError, ConnectTimeout
from httpcore._backends.anyio import AnyIOStream
from httpcore._backends.base import SOCKET_OPTION, AsyncNetworkBackend, AsyncNetworkStream
from httpcore._exceptions import map_exceptions

from app.net.ssrf import UnsafeURLError, resolve_and_validate


class SSRFSafeNetworkBackend(AsyncNetworkBackend):
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        if socket_options is None:
            socket_options = []

        try:
            resolved_ips = resolve_and_validate(host)
        except UnsafeURLError as exc:
            raise ConnectError(str(exc)) from exc

        exc_map = {
            TimeoutError: ConnectTimeout,
            OSError: ConnectError,
            anyio.BrokenResourceError: ConnectError,
        }

        last_error: Exception | None = None
        for ip in resolved_ips:
            try:
                with map_exceptions(exc_map):
                    with anyio.fail_after(timeout):
                        stream: anyio.abc.ByteStream = await anyio.connect_tcp(
                            remote_host=str(ip),
                            remote_port=port,
                            local_host=local_address,
                        )
                        for option in socket_options:
                            stream._raw_socket.setsockopt(*option)  # type: ignore[attr-defined]
                return AnyIOStream(stream)
            except ConnectError as exc:
                last_error = exc
                continue

        assert last_error is not None
        raise last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        raise NotImplementedError("unix sockets are not used for discovery fetches")

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)
