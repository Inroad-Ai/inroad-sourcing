"""SafeFetcher: redirects, streaming size/decompression limits, retries,
and content-type validation. Uses StreamingMockTransport (see
tests/mock_transport.py) rather than httpx.MockTransport, because
MockTransport's Response(content=...) is already fully buffered - it
can't exercise SafeFetcher's incremental, streamed read path at all."""

from __future__ import annotations

import gzip

import httpx
import pytest

from app.domain.budget import DiscoveryBudget
from app.domain.website_discovery import DiscoveryFailureReason, DiscoveryPolicy
from app.net.fetcher import FetchError, SafeFetcher
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio


def _policy(**overrides) -> DiscoveryPolicy:
    return DiscoveryPolicy(**overrides)


async def test_successful_fetch_returns_body_and_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(200, content=b"hello", headers={"content-type": "text/plain"})

    policy = _policy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    result = await fetcher.fetch("https://example.com/", budget=budget)
    assert result.status_code == 200
    assert result.body == b"hello"
    await fetcher.aclose()


async def test_follows_redirect_and_returns_final_response():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return streaming_response(301, headers={"location": "/new"})
        return streaming_response(200, content=b"final", headers={"content-type": "text/plain"})

    policy = _policy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    result = await fetcher.fetch("https://example.com/old", budget=budget)
    assert result.body == b"final"
    assert result.url.endswith("/new")
    await fetcher.aclose()


async def test_redirect_without_location_header_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(301)

    policy = _policy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    with pytest.raises(FetchError) as exc_info:
        await fetcher.fetch("https://example.com/", budget=budget)
    assert exc_info.value.reason == DiscoveryFailureReason.REDIRECT_REJECTED
    await fetcher.aclose()


async def test_too_many_redirects_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(301, headers={"location": "/next"})

    policy = _policy(max_redirects=2)
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    with pytest.raises(FetchError) as exc_info:
        await fetcher.fetch("https://example.com/", budget=budget)
    assert exc_info.value.reason == DiscoveryFailureReason.TOO_MANY_REDIRECTS
    await fetcher.aclose()


async def test_response_exceeding_max_bytes_is_rejected_mid_stream():
    big_body = b"x" * 1000

    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(200, content=big_body, headers={"content-type": "text/plain"})

    policy = _policy(max_response_bytes=100)
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    with pytest.raises(FetchError) as exc_info:
        await fetcher.fetch("https://example.com/", budget=budget)
    assert exc_info.value.reason == DiscoveryFailureReason.RESPONSE_TOO_LARGE
    await fetcher.aclose()


async def test_gzip_decompression_within_limit_succeeds():
    raw = b"a" * 500
    compressed = gzip.compress(raw)

    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(
            200,
            content=compressed,
            headers={"content-type": "text/plain", "content-encoding": "gzip"},
        )

    policy = _policy(max_decompressed_bytes=1000)
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    result = await fetcher.fetch("https://example.com/", budget=budget)
    assert result.body == raw
    await fetcher.aclose()


async def test_gzip_decompression_bomb_is_rejected_before_full_decompression():
    """A small compressed payload that would decompress far past the
    limit must be caught incrementally, not after being fully expanded in
    memory."""
    raw = b"a" * 1_000_000  # highly compressible, small on the wire
    compressed = gzip.compress(raw)

    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(
            200,
            content=compressed,
            headers={"content-type": "text/plain", "content-encoding": "gzip"},
        )

    policy = _policy(max_decompressed_bytes=1000, max_response_bytes=10_000_000)
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    with pytest.raises(FetchError) as exc_info:
        await fetcher.fetch("https://example.com/", budget=budget)
    assert exc_info.value.reason == DiscoveryFailureReason.RESPONSE_TOO_LARGE
    await fetcher.aclose()


async def test_unexpected_content_type_rejected_on_success_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(
            200, content=b"<html></html>", headers={"content-type": "text/html"}
        )

    policy = _policy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    with pytest.raises(FetchError) as exc_info:
        await fetcher.fetch(
            "https://example.com/sitemap.xml",
            budget=budget,
            accept_content_types=("application/xml", "text/xml"),
        )
    assert exc_info.value.reason == DiscoveryFailureReason.UNSUPPORTED_CONTENT
    await fetcher.aclose()


async def test_content_type_not_enforced_on_404_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(
            404, content=b"<html>not found</html>", headers={"content-type": "text/html"}
        )

    policy = _policy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    result = await fetcher.fetch(
        "https://example.com/robots.txt",
        budget=budget,
        accept_content_types=("text/plain",),
    )
    assert result.status_code == 404
    await fetcher.aclose()


async def test_retries_transient_5xx_then_succeeds():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] < 2:
            return streaming_response(503)
        return streaming_response(200, content=b"ok", headers={"content-type": "text/plain"})

    policy = _policy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    result = await fetcher.fetch("https://example.com/", budget=budget)
    assert result.status_code == 200
    assert attempts["count"] == 2
    await fetcher.aclose()


async def test_does_not_retry_4xx():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return streaming_response(404)

    policy = _policy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    result = await fetcher.fetch("https://example.com/", budget=budget)
    assert result.status_code == 404
    assert attempts["count"] == 1
    await fetcher.aclose()


async def test_rejects_unsafe_url_before_any_request():
    policy = _policy()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not reach the transport for an unsafe URL")

    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    with pytest.raises(FetchError) as exc_info:
        await fetcher.fetch("ftp://example.com/", budget=budget)
    assert exc_info.value.reason == DiscoveryFailureReason.UNSAFE_URL
    await fetcher.aclose()


async def test_budget_exhaustion_raises_fetch_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(200, content=b"ok", headers={"content-type": "text/plain"})

    policy = _policy(max_total_requests=1)
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)

    await fetcher.fetch("https://example.com/first", budget=budget)
    with pytest.raises(FetchError) as exc_info:
        await fetcher.fetch("https://example.com/second", budget=budget)
    assert exc_info.value.reason == DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED
    await fetcher.aclose()
