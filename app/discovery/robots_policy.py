"""Robots.txt policy evaluation for the crawl stage, built once per crawl
and held only for that crawl's lifetime - not a cross-run cache. Wraps
protego (github.com/scrapy/protego), an actively maintained, network-free
robots.txt parser used in production by Scrapy, rather than hand-rolling
path-matching logic. Distinct from app/discovery/robots_parser.py's
extract_sitemap_urls, which stays discovery's sitemap-only concern.

Scope of RFC 9309 compliance claimed: group selection (an explicit
user-agent group fully overrides the wildcard "*" group, never merged),
Allow/Disallow longest-match precedence, "*" and "$" pattern support,
graceful degradation on malformed input (verified directly against
garbage/binary/empty robots.txt content - protego never raises, it
degrades to an effectively-empty rule set that allows everything), and
the status-code rules of section 2.3.1 (from_response / for_fetch_failure).

Crawl-delay is not part of RFC 9309, but protego reads it and
ControlledCrawler honours it (see MAX_CRAWL_DELAY_SECONDS)."""

from __future__ import annotations

from dataclasses import dataclass

from protego import Protego

from app.domain.website_discovery import DiscoveryFailureReason
from app.net.identity import CRAWLER_PRODUCT_TOKEN

# Longer delays are not crawled at all: the research crawl's whole deadline
# would go on a handful of pages.
MAX_CRAWL_DELAY_SECONDS = 10.0

# RFC 9309 2.3.1.2 lets a crawler treat robots.txt as unavailable (4xx, no
# restrictions) after too many redirects; the fetcher also reports a redirect
# without a Location header this way.
_UNAVAILABLE_NOT_UNREACHABLE = frozenset(
    {DiscoveryFailureReason.TOO_MANY_REDIRECTS, DiscoveryFailureReason.REDIRECT_REJECTED}
)


@dataclass
class RobotsPolicy:
    _protego: Protego
    unreachable: bool = False

    @classmethod
    def allow_all(cls) -> RobotsPolicy:
        """No restrictions: robots.txt is missing or unavailable (4xx), or a
        crawl was configured not to read it."""
        return cls(_protego=Protego.parse(""))

    @classmethod
    def disallow_all(cls) -> RobotsPolicy:
        """Complete disallow: robots.txt is unreachable (5xx, 429, network
        error), so the site's rules are unknown."""
        return cls(_protego=Protego.parse("User-agent: *\nDisallow: /"), unreachable=True)

    @classmethod
    def parse(cls, robots_text: str) -> RobotsPolicy:
        """protego.Protego.parse never raises on malformed input - it
        degrades to an effectively-empty rule set (allow everything),
        verified directly against garbage/binary/empty input."""
        return cls(_protego=Protego.parse(robots_text))

    @classmethod
    def from_response(cls, status_code: int, body: bytes) -> RobotsPolicy:
        """RFC 9309 2.3.1: 2xx is parsed whatever its content type (an HTML
        page parses to no rules), 4xx other than 429 means no restrictions,
        and 429, 5xx or anything else means complete disallow."""
        if 200 <= status_code < 300:
            return cls.parse(body.decode("utf-8", errors="replace"))
        if 400 <= status_code < 500 and status_code != 429:
            return cls.allow_all()
        return cls.disallow_all()

    @classmethod
    def for_fetch_failure(cls, reason: DiscoveryFailureReason) -> RobotsPolicy:
        if reason in _UNAVAILABLE_NOT_UNREACHABLE:
            return cls.allow_all()
        return cls.disallow_all()

    def is_allowed(self, path: str) -> bool:
        return bool(self._protego.can_fetch(path, CRAWLER_PRODUCT_TOKEN))

    @property
    def crawl_delay(self) -> float | None:
        delay = self._protego.crawl_delay(CRAWLER_PRODUCT_TOKEN)
        return float(delay) if delay is not None and delay > 0 else None
