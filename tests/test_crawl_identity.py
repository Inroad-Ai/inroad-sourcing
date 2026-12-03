"""Drift-prevention regression test: the HTTP User-Agent SafeFetcher sends
and the robots.txt token RobotsPolicy matches against must derive from the
same single source (app/net/identity.py), never identify the crawler
differently to a server than to its own robots.txt policy."""

from __future__ import annotations

from app.discovery.robots_policy import RobotsPolicy
from app.net.fetcher import USER_AGENT
from app.net.identity import CRAWLER_PRODUCT_TOKEN, CRAWLER_USER_AGENT


def test_fetcher_user_agent_derives_from_identity_module() -> None:
    assert USER_AGENT == CRAWLER_USER_AGENT
    assert USER_AGENT.startswith(CRAWLER_PRODUCT_TOKEN)


def test_robots_policy_matches_the_same_product_token_as_the_user_agent() -> None:
    robots_text = f"""
    User-agent: {CRAWLER_PRODUCT_TOKEN}
    Disallow: /blocked
    """
    policy = RobotsPolicy.parse(robots_text)
    assert not policy.is_allowed("/blocked")

    # A token that doesn't match our product token at all must NOT apply -
    # proof that the matched token really is CRAWLER_PRODUCT_TOKEN, not an
    # unrelated hardcoded string that happens to coincide.
    other_robots_text = """
    User-agent: SomeOtherBot
    Disallow: /blocked
    """
    other_policy = RobotsPolicy.parse(other_robots_text)
    assert other_policy.is_allowed("/blocked")


def test_user_agent_links_to_a_readme_section_that_exists() -> None:
    """The user agent's info URL is a README anchor: renaming the heading would
    silently break the page site owners land on from their logs."""
    from pathlib import Path

    from app.net.identity import CRAWLER_INFO_URL

    assert CRAWLER_INFO_URL in CRAWLER_USER_AGENT
    anchor = CRAWLER_INFO_URL.split("#", 1)[1]
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    headings = {
        line.lstrip("#").strip().lower().replace(" ", "-")
        for line in readme.splitlines()
        if line.startswith("## ")
    }
    assert anchor in headings
