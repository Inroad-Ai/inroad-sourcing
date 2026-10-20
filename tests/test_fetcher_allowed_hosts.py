"""SafeFetcher's allowed_hosts: exact-host, https-only, default-port-only,
validated on the initial URL and on every redirect hop, and always layered
on top of (never instead of) the connect-time DNS/IP protections."""

from __future__ import annotations

import httpx
import pytest

from app.domain.budget import DiscoveryBudget
from app.domain.website_discovery import DiscoveryFailureReason, DiscoveryPolicy
from app.net.fetcher import FetchError, SafeFetcher
from app.net.ssrf import UnsafeURLError, validate_allowed_destination
from tests.mock_transport import StreamingMockTransport, streaming_response

ALLOWED = frozenset({"api.lever.co"})


class Recorder:
    """Records every request that reaches the transport."""

    def __init__(self, handler) -> None:
        self.hosts: list[str] = []
        self._handler = handler
        self.transport = StreamingMockTransport(self._record)

    def _record(self, request: httpx.Request) -> httpx.Response:
        self.hosts.append(request.url.host)
        return self._handler(request)


async def _fetch(url: str, recorder: Recorder, **kwargs):
    policy = DiscoveryPolicy()
    fetcher = SafeFetcher(policy, transport=recorder.transport)
    try:
        return await fetcher.fetch(
            url, budget=DiscoveryBudget(policy), allowed_hosts=ALLOWED, **kwargs
        )
    finally:
        await fetcher.aclose()


@pytest.mark.parametrize(
    "url",
    [
        "http://api.lever.co/v0/postings/x",  # not https
        "https://api.lever.co:8443/v0/postings/x",  # non-default port
        "https://api.lever.co.evil.com/v0/postings/x",  # suffix look-alike
        "https://evilapi.lever.co/v0/postings/x",  # prefix look-alike
        "https://sub.api.lever.co/v0/postings/x",  # subdomain
        "https://api.lever.co./v0/postings/x",  # trailing dot
        "https://user:pw@api.lever.co/v0/postings/x",  # credentials
        "https://127.0.0.1/v0/postings/x",  # IP literal
        "https://example.com/x",
    ],
)
async def test_disallowed_initial_url_is_rejected_before_any_request(url):
    recorder = Recorder(lambda r: streaming_response(200, content=b"[]"))
    with pytest.raises(FetchError) as exc_info:
        await _fetch(url, recorder)
    assert exc_info.value.reason == DiscoveryFailureReason.UNSAFE_URL
    assert recorder.hosts == []


async def test_allowed_host_is_fetched_and_uppercase_host_is_normalized():
    recorder = Recorder(
        lambda r: streaming_response(
            200, content=b"[]", headers={"content-type": "application/json"}
        )
    )
    response = await _fetch("https://API.LEVER.CO/v0/postings/x", recorder)
    assert response.status_code == 200
    assert recorder.hosts == ["api.lever.co"]


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example.com/x",  # different host
        "http://api.lever.co/x",  # downgrade to http
        "https://api.lever.co:8443/x",  # different port
        "https://169.254.169.254/latest/meta-data",  # metadata IP
    ],
)
async def test_redirect_to_a_disallowed_destination_is_rejected_without_following(location):
    recorder = Recorder(lambda r: streaming_response(302, headers={"location": location}))
    with pytest.raises(FetchError) as exc_info:
        await _fetch("https://api.lever.co/v0/postings/x", recorder)
    assert exc_info.value.reason == DiscoveryFailureReason.REDIRECT_REJECTED
    assert recorder.hosts == ["api.lever.co"]  # the redirect target was never requested


async def test_redirect_within_allowed_host_is_followed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return streaming_response(301, headers={"location": "/new"})
        return streaming_response(200, content=b"[]", headers={"content-type": "application/json"})

    recorder = Recorder(handler)
    response = await _fetch("https://api.lever.co/old", recorder)
    assert response.url.endswith("/new")


async def test_requests_advertise_gzip_only():
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-encoding"))
        return streaming_response(200, content=b"[]", headers={"content-type": "application/json"})

    await _fetch("https://api.lever.co/x", Recorder(handler))
    assert seen == ["gzip"]


async def test_without_allowed_hosts_behavior_is_unchanged():
    recorder = Recorder(lambda r: streaming_response(200, content=b"ok"))
    policy = DiscoveryPolicy()
    fetcher = SafeFetcher(policy, transport=recorder.transport)
    result = await fetcher.fetch("http://example.com/", budget=DiscoveryBudget(policy))
    assert result.body == b"ok"
    await fetcher.aclose()


def test_validate_allowed_destination_accepts_exact_host_only():
    validate_allowed_destination("https://api.lever.co/v0/x", ALLOWED)
    validate_allowed_destination("https://api.lever.co:443/v0/x", ALLOWED)
    with pytest.raises(UnsafeURLError):
        validate_allowed_destination("https://api.lever.co:99999/x", ALLOWED)  # invalid port
