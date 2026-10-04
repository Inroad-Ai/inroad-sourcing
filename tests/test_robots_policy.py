"""app/discovery/robots_policy.py: RobotsPolicy wraps protego, an actively
maintained, network-free robots.txt parser. These tests exercise protego
directly through our wrapper - not a hand-rolled fallback - confirming
group selection, longest-match precedence, wildcard/end-anchor support,
and graceful degradation on malformed input."""

from __future__ import annotations

from app.discovery.robots_policy import RobotsPolicy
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
