"""A streaming-capable fake httpx transport for discovery tests.

httpx.MockTransport builds its Response with content=..., which httpx
eagerly materializes - is_stream_consumed is already True the moment the
response comes back, so SafeFetcher's stream=True send() plus
aiter_raw() (needed to enforce byte limits while reading, not after
buffering - see fetcher.py) raises StreamConsumed against a real
MockTransport. Building the Response with stream=httpx.ByteStream(...)
instead keeps it genuinely streamable, matching how a real transport
behaves, so these tests exercise SafeFetcher's actual streaming code path
rather than skipping it."""

from __future__ import annotations

from collections.abc import Callable

import httpx

Handler = Callable[[httpx.Request], httpx.Response]


def streaming_response(
    status_code: int,
    *,
    content: bytes = b"",
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
) -> httpx.Response:
    return httpx.Response(
        status_code,
        headers=headers,
        stream=httpx.ByteStream(content),
    )


class StreamingMockTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler: Handler) -> None:
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        return self._handler(request)
