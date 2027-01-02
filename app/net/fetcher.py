"""The only module that issues outbound HTTP requests for discovery. Owns
SSRF validation (via SSRFSafeTransport), a bounded manual redirect loop
(each hop independently revalidated), explicit timeouts, streamed
size-limited reads, incremental gzip decompression with its own limit,
bounded retries, and the shared Budget (DiscoveryBudget or CrawlBudget).
Nothing upstream of this module touches httpx directly."""

from __future__ import annotations

import io
import logging
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

import httpx

from app.core import intake_log
from app.domain.budget import Budget, BudgetExceededError
from app.domain.website_discovery import DiscoveryFailureReason
from app.net.identity import CRAWLER_USER_AGENT
from app.net.ssrf import UnsafeURLError, validate_allowed_destination, validate_url_shape
from app.net.transport import SSRFSafeTransport

logger = logging.getLogger(__name__)

USER_AGENT = CRAWLER_USER_AGENT

# Narrow on purpose: retrying a malformed request, an SSRF rejection, or an
# oversized response would just repeat the same failure. Only genuinely
# transient conditions are retried.
_RETRYABLE_STATUS_CODES = {502, 503, 504}
_MAX_RETRIES = 2


class FetchPolicy(Protocol):
    """Structural type for whatever policy SafeFetcher needs - satisfied
    by both DiscoveryPolicy and CrawlPolicy without either depending on
    the other or on a shared base class, same pattern as Budget. Read-only
    properties, not plain attributes, since both concrete policies are
    frozen dataclasses."""

    @property
    def max_redirects(self) -> int: ...
    @property
    def max_response_bytes(self) -> int: ...
    @property
    def max_decompressed_bytes(self) -> int: ...
    @property
    def connect_timeout_seconds(self) -> float: ...
    @property
    def read_timeout_seconds(self) -> float: ...
    @property
    def write_timeout_seconds(self) -> float: ...
    @property
    def pool_timeout_seconds(self) -> float: ...


class FetchError(Exception):
    def __init__(self, reason: DiscoveryFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class FetchedResponse:
    url: str
    status_code: int
    content_type: str | None
    body: bytes
    # Kept deliberately narrow - only what a future freshness/caching PR
    # needs, never arbitrary response headers. No conditional-request
    # logic uses these yet.
    etag: str | None = None
    last_modified: str | None = None
    # Every X-Robots-Tag header value, unparsed (a response may send several).
    # Interpreting them is the caller's business (app/signals/robots_directives.py).
    robots_tags: tuple[str, ...] = ()
    # Rate-limit headers, for API callers that must stop when told to
    # (GitHub's X-RateLimit-Remaining, any Retry-After). Unparsed.
    retry_after: str | None = None
    rate_limit_remaining: str | None = None

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def raw_size_bytes(self) -> int:
        return len(self.body)


class SafeFetcher:
    def __init__(
        self,
        policy: FetchPolicy,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._policy = policy
        # Optional on the policy (not part of FetchPolicy, so every existing
        # policy keeps the default): a paced provider sets 0 so that a retry
        # goes back through its rate gate instead of straight to the network.
        self._max_retries: int = getattr(policy, "max_retries", _MAX_RETRIES)
        self._transport = transport if transport is not None else SSRFSafeTransport()
        self._client = httpx.AsyncClient(
            transport=self._transport,
            follow_redirects=False,
            timeout=httpx.Timeout(
                connect=policy.connect_timeout_seconds,
                read=policy.read_timeout_seconds,
                write=policy.write_timeout_seconds,
                pool=policy.pool_timeout_seconds,
            ),
            # gzip only: it is the one content-encoding _read_limited_body
            # decompresses (and size-limits). Advertising more would let a
            # server answer in an encoding that arrives as undecoded bytes.
            # Accept-Language asks servers that negotiate by header for
            # English; sites that key language off the URL are handled at
            # discovery (app/discovery/locale_filter.py).
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "gzip",
                "Accept-Language": "en-US,en;q=0.9",
                # Keyed or identifying sources (auth, User-Agent). Sent on
                # every hop, so callers pin allowed_hosts to the one host.
                **(extra_headers or {}),
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        url: str,
        *,
        budget: Budget,
        accept_content_types: tuple[str, ...] | None = None,
        allowed_hosts: frozenset[str] | None = None,
        allow_redirect: Callable[[str], bool] | None = None,
        json_body: bytes | None = None,
    ) -> FetchedResponse:
        """`allowed_hosts`, when given, restricts the initial URL and every
        redirect hop to those exact hosts over https (see
        validate_allowed_destination). It is an extra pre-check: the
        connect-time DNS/IP validation applies regardless.

        `allow_redirect`, when given, is asked about every redirect target
        before it is requested (e.g. the caller's robots.txt rules); a
        refusal is REDIRECT_REJECTED and the target is never fetched.

        `json_body`, when given, makes the request a POST with that
        already-serialized JSON body (for read-only listing APIs that only
        take POST, e.g. Workday). A redirect is then REDIRECT_REJECTED:
        following it would either silently turn the request into a GET or
        replay the body to another URL, and neither is wanted."""
        try:
            response = await self._fetch(
                url,
                budget=budget,
                accept_content_types=accept_content_types,
                allowed_hosts=allowed_hosts,
                allow_redirect=allow_redirect,
                json_body=json_body,
            )
        except FetchError as exc:
            intake_log.note_failure(exc.reason.value)
            raise
        except BudgetExceededError:
            intake_log.note_failure("request_limit_reached")
            raise
        if not response.is_success:
            intake_log.note_failure(f"http_{response.status_code}")
        return response

    async def _fetch(
        self,
        url: str,
        *,
        budget: Budget,
        accept_content_types: tuple[str, ...] | None,
        allowed_hosts: frozenset[str] | None,
        allow_redirect: Callable[[str], bool] | None,
        json_body: bytes | None,
    ) -> FetchedResponse:
        current_url = url
        for redirect_count in range(self._policy.max_redirects + 1):
            try:
                hostname = validate_url_shape(current_url)
            except UnsafeURLError as exc:
                raise FetchError(DiscoveryFailureReason.UNSAFE_URL, str(exc)) from exc
            del hostname  # validated for shape; SSRFSafeNetworkBackend re-resolves at connect time

            if allowed_hosts is not None:
                try:
                    validate_allowed_destination(current_url, allowed_hosts)
                except UnsafeURLError as exc:
                    reason = (
                        DiscoveryFailureReason.UNSAFE_URL
                        if redirect_count == 0
                        else DiscoveryFailureReason.REDIRECT_REJECTED
                    )
                    raise FetchError(reason, str(exc)) from exc

            response = await self._fetch_once(current_url, budget=budget, json_body=json_body)

            if response.is_redirect:
                # Opened with stream=True: release the connection now, not at
                # garbage collection (the redirect body is never read).
                await response.aclose()
                if json_body is not None:
                    raise FetchError(
                        DiscoveryFailureReason.REDIRECT_REJECTED,
                        f"POST to {current_url} was redirected; not followed",
                    )
                location = response.headers.get("location")
                if not location:
                    raise FetchError(
                        DiscoveryFailureReason.REDIRECT_REJECTED,
                        f"redirect response from {current_url} had no Location header",
                    )
                current_url = _resolve_redirect(current_url, location)
                if allow_redirect is not None and not allow_redirect(current_url):
                    raise FetchError(
                        DiscoveryFailureReason.REDIRECT_REJECTED,
                        "redirect target refused by the caller's policy",
                    )
                continue

            body = await self._read_limited_body(response)
            # A 4xx/5xx body is whatever the server felt like sending (often
            # an HTML error page) - content-type expectations only make
            # sense to enforce on a successful response.
            content_type = (
                _validate_content_type(response, accept_content_types)
                if response.is_success
                else response.headers.get("content-type")
            )
            return FetchedResponse(
                url=str(response.url),
                status_code=response.status_code,
                content_type=content_type,
                body=body,
                etag=response.headers.get("etag"),
                last_modified=response.headers.get("last-modified"),
                robots_tags=tuple(response.headers.get_list("x-robots-tag")),
                retry_after=response.headers.get("retry-after"),
                rate_limit_remaining=response.headers.get("x-ratelimit-remaining"),
            )

        raise FetchError(
            DiscoveryFailureReason.TOO_MANY_REDIRECTS,
            f"exceeded max_redirects ({self._policy.max_redirects}) fetching {url}",
        )

    async def _fetch_once(
        self, url: str, *, budget: Budget, json_body: bytes | None = None
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                budget.consume_request()
            except BudgetExceededError as exc:
                raise FetchError(exc.reason, exc.message) from exc

            try:
                if json_body is None:
                    request = self._client.build_request("GET", url)
                else:
                    request = self._client.build_request(
                        "POST",
                        url,
                        content=json_body,
                        headers={"Content-Type": "application/json", "Accept": "application/json"},
                    )
                response = await self._client.send(request, stream=True)
            except httpx.ConnectTimeout as exc:
                last_exc = exc
                raise FetchError(
                    DiscoveryFailureReason.CONNECT_TIMEOUT, f"connect timeout fetching {url}"
                ) from exc
            except httpx.ReadTimeout as exc:
                last_exc = exc
                raise FetchError(
                    DiscoveryFailureReason.READ_TIMEOUT, f"read timeout fetching {url}"
                ) from exc
            except httpx.ConnectError as exc:
                raise FetchError(
                    DiscoveryFailureReason.UNSAFE_URL
                    if "unsafe" in str(exc).lower() or "resolved to" in str(exc).lower()
                    else DiscoveryFailureReason.DNS_FAILURE,
                    str(exc),
                ) from exc
            except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                if isinstance(exc, httpx.RemoteProtocolError) and _is_unparseable_location(exc):
                    raise FetchError(
                        DiscoveryFailureReason.REDIRECT_REJECTED,
                        f"redirect from {url} has an unparseable Location",
                    ) from exc
                last_exc = exc
                if attempt < self._max_retries:
                    continue
                raise FetchError(
                    DiscoveryFailureReason.DNS_FAILURE, f"network error fetching {url}: {exc}"
                ) from exc

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                await response.aclose()
                continue

            return response

        assert last_exc is not None
        raise FetchError(DiscoveryFailureReason.DNS_FAILURE, str(last_exc))

    async def _read_limited_body(self, response: httpx.Response) -> bytes:
        max_bytes = self._policy.max_response_bytes
        is_gzip = "gzip" in (response.headers.get("content-encoding") or "").lower()

        buffer = io.BytesIO()
        total = 0
        decompressor = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16) if is_gzip else None
        decompressed_total = 0

        try:
            async for chunk in response.aiter_raw():
                total += len(chunk)
                if total > max_bytes:
                    raise FetchError(
                        DiscoveryFailureReason.RESPONSE_TOO_LARGE,
                        f"response from {response.url} exceeded max_response_bytes",
                    )
                if decompressor is not None:
                    decompressed = decompressor.decompress(
                        chunk, self._policy.max_decompressed_bytes - decompressed_total + 1
                    )
                    decompressed_total += len(decompressed)
                    if decompressed_total > self._policy.max_decompressed_bytes:
                        raise FetchError(
                            DiscoveryFailureReason.RESPONSE_TOO_LARGE,
                            f"decompressed body from {response.url} exceeded "
                            "max_decompressed_bytes",
                        )
                    buffer.write(decompressed)
                else:
                    buffer.write(chunk)
        finally:
            await response.aclose()

        # getvalue() shares the buffer: no second full copy of a big body.
        return buffer.getvalue()


def _resolve_redirect(current_url: str, location: str) -> str:
    """The next hop's URL, or a typed rejection if the server's Location
    cannot be resolved. urljoin raises ValueError for e.g. an unbalanced IPv6
    bracket; left alone it would escape as an untyped error from a response
    we do not control. (Locations httpx itself cannot parse never get this
    far - see _is_unparseable_location.)"""
    try:
        return urljoin(current_url, location)
    except ValueError as exc:
        raise FetchError(
            DiscoveryFailureReason.REDIRECT_REJECTED,
            f"redirect from {current_url} has an unparseable Location",
        ) from exc


def _is_unparseable_location(exc: httpx.RemoteProtocolError) -> bool:
    """httpx builds the redirect request inside send() even though we never
    follow redirects, and raises RemoteProtocolError("Invalid URL in location
    header: ...") when the Location is malformed (NUL or oversized host,
    unbalanced bracket, ...). That is the server's answer, not a transient
    network fault: retrying it just sends the same request again. Matching on
    the message is the only handle httpx gives (the error has no type or
    cause); tests/test_fetcher_allowed_hosts.py pins it, so an httpx upgrade
    that changes the wording fails there instead of silently reverting to
    retrying."""
    return "location header" in str(exc).lower()


def _validate_content_type(
    response: httpx.Response, accept_content_types: tuple[str, ...] | None
) -> str | None:
    content_type = response.headers.get("content-type")
    if accept_content_types is None or content_type is None:
        return content_type
    base_type = content_type.split(";")[0].strip().lower()
    if base_type in accept_content_types:
        return content_type
    raise FetchError(
        DiscoveryFailureReason.UNSUPPORTED_CONTENT,
        f"unexpected content-type {content_type!r} from {response.url}",
    )


def strip_fragment(url: str) -> str:
    parts = urlsplit(url)
    return parts._replace(fragment="").geturl()
