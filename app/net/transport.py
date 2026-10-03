"""The httpx transport discovery traffic goes through. Built entirely on
public httpx/httpcore APIs:

- httpx.AsyncBaseTransport is httpx's own documented custom-transport
  extension point.
- httpcore.AsyncConnectionPool(network_backend=...) is a public, documented
  constructor argument.
- httpcore.default_ssl_context() is httpcore's own public helper for the
  same verifying SSLContext httpx would otherwise build internally - TLS
  verification is never weakened or bypassed here.

httpx.AsyncHTTPTransport does not expose network_backend on its public
constructor (it only accepts it as part of building httpcore.AsyncConnectionPool
internally, with no override), so reusing it would mean reaching into its
private `_pool` attribute. This transport exists instead of that, mirroring
AsyncHTTPTransport.handle_async_request's own (public, small) bridge code
from httpx.Request/Response to httpcore.Request/Response."""

from __future__ import annotations

import contextlib
import typing

import httpcore
import httpx

from app.net.backend import SSRFSafeNetworkBackend

# Mirrors httpx's own private httpcore->httpx exception map (see
# httpx._transports.default.HTTPCORE_EXC_MAP) using only publicly exported
# exception classes on both sides, since that map itself isn't public.
_EXC_MAP: dict[type[Exception], type[httpx.HTTPError]] = {
    httpcore.TimeoutException: httpx.TimeoutException,
    httpcore.ConnectTimeout: httpx.ConnectTimeout,
    httpcore.ReadTimeout: httpx.ReadTimeout,
    httpcore.WriteTimeout: httpx.WriteTimeout,
    httpcore.PoolTimeout: httpx.PoolTimeout,
    httpcore.NetworkError: httpx.NetworkError,
    httpcore.ConnectError: httpx.ConnectError,
    httpcore.ReadError: httpx.ReadError,
    httpcore.WriteError: httpx.WriteError,
    httpcore.ProxyError: httpx.ProxyError,
    httpcore.UnsupportedProtocol: httpx.UnsupportedProtocol,
    httpcore.ProtocolError: httpx.ProtocolError,
    httpcore.LocalProtocolError: httpx.LocalProtocolError,
    httpcore.RemoteProtocolError: httpx.RemoteProtocolError,
}


@contextlib.contextmanager
def _map_httpcore_exceptions() -> typing.Iterator[None]:
    try:
        yield
    except Exception as exc:
        mapped = _EXC_MAP.get(type(exc))
        if mapped is None:
            raise
        raise mapped(str(exc)) from exc


class SSRFSafeTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, max_connections: int = 10, max_keepalive_connections: int = 5) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpcore.default_ssl_context(),
            network_backend=SSRFSafeNetworkBackend(),
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            retries=0,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, typing.AsyncIterable)

        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _map_httpcore_exceptions():
            resp = await self._pool.handle_async_request(req)
        assert isinstance(resp.stream, typing.AsyncIterable)

        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_wrap_stream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def _wrap_stream(stream: typing.AsyncIterable[bytes]) -> httpx.AsyncByteStream:
    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            async for chunk in stream:
                yield chunk

        async def aclose(self) -> None:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()

    return _Stream()
