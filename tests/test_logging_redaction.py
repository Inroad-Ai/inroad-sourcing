"""P10: HTTP client logging can never emit a URL path or query - which for
people pages can name a person - while application logs are unchanged.
Every name and address here is invented."""

from __future__ import annotations

import io
import json
import logging

import httpx
import pytest

from app.core.logging import HttpUrlRedactionFilter, configure_logging, redact_urls
from app.domain.budget import DiscoveryBudget
from app.domain.website_discovery import DiscoveryPolicy
from app.net.fetcher import FetchError, SafeFetcher
from tests.mock_transport import StreamingMockTransport, streaming_response

SENSITIVE = (
    "jane-doe",
    "Jane",
    "john.smith",
    "jane%40acme.test",
    "jane@acme.test",
    "token=s3cret",
    "s3cret",
    "/team/",
    "/people/",
)
PERSON_URL = "https://acme.test/team/jane-doe?email=jane%40acme.test&token=s3cret"


@pytest.fixture
def captured():
    """configure_logging() as the app runs it, into a buffer; logging state
    is restored afterwards."""
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    saved_levels = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    configure_logging()
    stream = io.StringIO()
    root.handlers[0].setStream(stream)  # type: ignore[attr-defined]
    root.setLevel(logging.DEBUG)  # the worst case: everything on
    try:
        yield stream
    finally:
        root.handlers, root.level = saved
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)


def lines(stream: io.StringIO) -> list[dict]:
    """Our records only (the root is at DEBUG, so asyncio's are there too)."""
    parsed = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    return [line for line in parsed if line["logger"].startswith(("app.", "httpx", "httpcore"))]


def assert_clean(text: str) -> None:
    for value in SENSITIVE:
        assert value not in text, value


# --- the redactor --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (PERSON_URL, "https://acme.test/[redacted]"),
        ("http://acme.test/", "http://acme.test/[redacted]"),
        (
            "https://user:pw@www.acme.test:8443/people/john.smith#x",
            "https://www.acme.test:8443/[redacted]",
        ),
        (
            "see 'https://acme.test/a?b=c' and https://x.test/d",
            "see 'https://acme.test/[redacted]' and https://x.test/[redacted]",
        ),
        ("no url here", "no url here"),
    ],
)
def test_redact_urls(raw, expected):
    assert redact_urls(raw) == expected


# --- real HTTP client logging --------------------------------------------------------


async def _request(transport: httpx.AsyncBaseTransport, url: str) -> None:
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get(url)


async def test_request_lines_are_suppressed_at_info_and_redacted_if_enabled(captured):
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    await _request(transport, PERSON_URL)
    assert lines(captured) == []  # INFO request lines are off
    logging.getLogger("httpx").setLevel(logging.INFO)  # someone turns them back on
    await _request(transport, PERSON_URL)
    (line,) = lines(captured)
    assert "https://acme.test/[redacted]" in line["message"]
    assert_clean(captured.getvalue())


async def test_redirects_404s_and_failures_through_safe_fetcher_leak_nothing(captured):
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    logging.getLogger("httpcore").setLevel(logging.DEBUG)

    def route(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == PERSON_URL:
            return streaming_response(302, headers={"location": "/people/john.smith?token=s3cret"})
        if url.startswith("https://acme.test/people/"):
            return streaming_response(404)
        raise httpx.ConnectError(f"unreachable {url}", request=request)

    fetcher = SafeFetcher(DiscoveryPolicy(), transport=StreamingMockTransport(route))
    try:
        response = await fetcher.fetch(PERSON_URL, budget=DiscoveryBudget(DiscoveryPolicy()))
        assert response.status_code == 404
        with pytest.raises(FetchError):
            await fetcher.fetch(
                "https://acme.test/team/john.smith?token=s3cret",
                budget=DiscoveryBudget(DiscoveryPolicy()),
            )
    finally:
        await fetcher.aclose()
    assert lines(captured)  # the hops were logged...
    assert_clean(captured.getvalue())  # ...without their paths or queries


async def test_http_exceptions_are_redacted_wherever_they_are_logged(captured):
    app_logger = logging.getLogger("app.services.example")
    request = httpx.Request("GET", PERSON_URL)
    try:
        httpx.Response(404, request=request).raise_for_status()
    except httpx.HTTPStatusError:
        app_logger.exception("fetch failed")
    try:
        try:
            raise httpx.ConnectError(f"cannot reach {PERSON_URL}", request=request)
        except httpx.ConnectError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError:
        app_logger.exception("wrapped failure")
    text = captured.getvalue()
    assert text.count("[redacted]") >= 2
    assert_clean(text)


async def test_structured_fields_from_the_http_layer_are_redacted(captured):
    logging.getLogger("app.net.fetcher").warning(
        "hop", extra={"extra_fields": {"url": PERSON_URL, "attempt": 2}}
    )
    (line,) = lines(captured)
    assert line["url"] == "https://acme.test/[redacted]" and line["attempt"] == 2


async def test_application_logs_are_untouched(captured):
    logging.getLogger("app.services.research").info(
        "discovered", extra={"extra_fields": {"root_url": "https://acme.test/about"}}
    )
    try:
        raise ValueError("plain application error at https://acme.test/about")
    except ValueError:
        logging.getLogger("app.jobs.example").exception("job failed")
    first, second = lines(captured)
    assert first["root_url"] == "https://acme.test/about"
    assert "https://acme.test/about" in second["exc_info"]


def test_the_filter_is_installed_on_the_handler_not_a_logger():
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        configure_logging()
        assert any(isinstance(f, HttpUrlRedactionFilter) for f in root.handlers[0].filters)
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
    finally:
        root.handlers, root.level = saved
