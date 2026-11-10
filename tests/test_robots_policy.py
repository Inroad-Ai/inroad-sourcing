"""app/discovery/robots_policy.py: RobotsPolicy wraps protego, an actively
maintained, network-free robots.txt parser. These tests exercise protego
directly through our wrapper - not a hand-rolled fallback - confirming
group selection, longest-match precedence, wildcard/end-anchor support,
and graceful degradation on malformed input."""

from __future__ import annotations

import pytest

from app.discovery.robots_policy import RobotsPolicy
from app.domain.website_discovery import DiscoveryFailureReason
from app.net.identity import CRAWLER_PRODUCT_TOKEN


def test_empty_robots_txt_allows_everything() -> None:
    policy = RobotsPolicy.parse("")
    assert policy.is_allowed("/anything")
    assert policy.is_allowed("/")


def test_wildcard_group_disallow_blocks_matching_path() -> None:
    policy = RobotsPolicy.parse(
        """
        User-agent: *
        Disallow: /private/
        """
    )
    assert not policy.is_allowed("/private/secret")
    assert policy.is_allowed("/public/page")


def test_explicit_agent_group_fully_overrides_wildcard_group() -> None:
    robots_text = f"""
    User-agent: *
    Disallow: /private/

    User-agent: {CRAWLER_PRODUCT_TOKEN}
    Disallow: /careers
    """
    policy = RobotsPolicy.parse(robots_text)
    # Our own group doesn't mention /private/, and since an explicit
    # agent-specific group fully replaces the wildcard group (never
    # merged), /private/ is NOT disallowed for us.
    assert policy.is_allowed("/private/secret")
    assert not policy.is_allowed("/careers")
    assert policy.is_allowed("/about")


def test_allow_overrides_disallow_via_longest_match() -> None:
    policy = RobotsPolicy.parse(
        """
        User-agent: *
        Disallow: /blog/
        Allow: /blog/public/
        """
    )
    assert not policy.is_allowed("/blog/private/post")
    assert policy.is_allowed("/blog/public/post")


def test_trailing_wildcard_matches_prefix() -> None:
    policy = RobotsPolicy.parse(
        """
        User-agent: *
        Disallow: /api/*
        """
    )
    assert not policy.is_allowed("/api/v1/anything")
    assert policy.is_allowed("/about")


def test_end_anchor_matches_exact_path_only() -> None:
    policy = RobotsPolicy.parse(
        """
        User-agent: *
        Disallow: /exact-page$
        """
    )
    assert not policy.is_allowed("/exact-page")
    assert policy.is_allowed("/exact-page-2")


def test_malformed_line_does_not_abort_parsing_of_the_rest() -> None:
    policy = RobotsPolicy.parse(
        """
        User-agent: *
        ThisIsNotADirective
        Disallow: /private/
        """
    )
    assert not policy.is_allowed("/private/secret")
    assert policy.is_allowed("/public")


def test_binary_garbage_content_allows_everything() -> None:
    policy = RobotsPolicy.parse("\x00\x01\x02 not robots txt at all €€€")
    assert policy.is_allowed("/anything")


def test_comments_only_file_allows_everything() -> None:
    policy = RobotsPolicy.parse(
        """
        # this robots.txt has no real directives
        # just comments
        """
    )
    assert policy.is_allowed("/anything")


def test_allow_all_classmethod_allows_everything() -> None:
    policy = RobotsPolicy.allow_all()
    assert policy.is_allowed("/anything")
    assert policy.is_allowed("/private/secret")


# --- RFC 9309 2.3.1 status rules and Crawl-delay ----------------------------


def test_2xx_is_parsed() -> None:
    policy = RobotsPolicy.from_response(200, b"User-agent: *\nDisallow: /x\n")
    assert not policy.is_allowed("/x")
    assert policy.is_allowed("/y")
    assert not policy.unreachable


def test_2xx_html_body_parses_to_no_rules() -> None:
    policy = RobotsPolicy.from_response(200, b"<html><body>Welcome</body></html>")
    assert policy.is_allowed("/")
    assert not policy.unreachable


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 451])
def test_4xx_other_than_429_means_no_restrictions(status: int) -> None:
    policy = RobotsPolicy.from_response(status, b"")
    assert policy.is_allowed("/anything")
    assert not policy.unreachable


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 599, 304])
def test_429_5xx_and_unexpected_statuses_disallow_everything(status: int) -> None:
    policy = RobotsPolicy.from_response(status, b"User-agent: *\nAllow: /\n")
    assert not policy.is_allowed("/")
    assert not policy.is_allowed("/about")
    assert policy.unreachable


@pytest.mark.parametrize(
    "reason",
    [
        DiscoveryFailureReason.DNS_FAILURE,
        DiscoveryFailureReason.CONNECT_TIMEOUT,
        DiscoveryFailureReason.READ_TIMEOUT,
        DiscoveryFailureReason.UNSAFE_URL,
        DiscoveryFailureReason.RESPONSE_TOO_LARGE,
    ],
)
def test_network_failures_disallow_everything(reason: DiscoveryFailureReason) -> None:
    policy = RobotsPolicy.for_fetch_failure(reason)
    assert not policy.is_allowed("/")
    assert policy.unreachable


@pytest.mark.parametrize(
    "reason",
    [DiscoveryFailureReason.TOO_MANY_REDIRECTS, DiscoveryFailureReason.REDIRECT_REJECTED],
)
def test_redirect_failures_count_as_unavailable(reason: DiscoveryFailureReason) -> None:
    policy = RobotsPolicy.for_fetch_failure(reason)
    assert policy.is_allowed("/")
    assert not policy.unreachable


@pytest.mark.parametrize(
    ("robots_text", "expected"),
    [
        ("User-agent: *\nCrawl-delay: 5\n", 5.0),
        ("User-agent: *\nCrawl-delay: 0.5\n", 0.5),
        ("User-agent: *\nCrawl-delay: 0\n", None),
        ("User-agent: *\nCrawl-delay: soon\n", None),
        ("User-agent: *\nDisallow: /x\n", None),
        (
            f"User-agent: {CRAWLER_PRODUCT_TOKEN}\nCrawl-delay: 3\n\n"
            "User-agent: *\nCrawl-delay: 1\n",
            3.0,
        ),
        ("User-agent: OtherBot\nCrawl-delay: 9\n", None),
    ],
)
def test_crawl_delay_for_our_agent(robots_text: str, expected: float | None) -> None:
    assert RobotsPolicy.parse(robots_text).crawl_delay == expected
