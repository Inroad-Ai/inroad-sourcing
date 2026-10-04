"""Robots.txt policy evaluation for the crawl stage, built once per crawl
and held only for that crawl's lifetime - not a cross-run cache. Wraps
protego (github.com/scrapy/protego), an actively maintained, network-free
robots.txt parser used in production by Scrapy, rather than hand-rolling
path-matching logic. Distinct from app/discovery/robots_parser.py's
extract_sitemap_urls, which stays discovery's sitemap-only concern and is
untouched by this module.

Scope of RFC 9309 compliance claimed: group selection (an explicit
user-agent group fully overrides the wildcard "*" group, never merged),
Allow/Disallow longest-match precedence, "*" and "$" pattern support, and
graceful degradation on malformed input (verified directly against
garbage/binary/empty robots.txt content - protego never raises, it
degrades to an effectively-empty rule set that allows everything).

Not implemented here: Crawl-delay enforcement (protego exposes
crawl_delay, but ControlledCrawler does not act on it - politeness is
handled via per_host_concurrency instead) and Sitemap: extraction (stays
discovery's job via the existing extract_sitemap_urls). This is stated
explicitly rather than claimed as full RFC 9309 compliance."""

from __future__ import annotations

from dataclasses import dataclass

from protego import Protego

from app.net.identity import CRAWLER_PRODUCT_TOKEN


@dataclass
class RobotsPolicy:
    _protego: Protego

    @classmethod
    def allow_all(cls) -> RobotsPolicy:
        """Used when robots.txt is missing (404), unreachable (fetch
        error/timeout), or its body can't be parsed at all. Documented
        behavior: absence or fetch failure never blocks a crawl - only an
        explicit, successfully-parsed Disallow does."""
        return cls(_protego=Protego.parse(""))

    @classmethod
    def parse(cls, robots_text: str) -> RobotsPolicy:
        """protego.Protego.parse never raises on malformed input - it
        degrades to an effectively-empty rule set (allow everything),
        verified directly against garbage/binary/empty input. The caller
        (ControlledCrawler) still wraps the fetch+parse call for defense
        in depth against a future protego version changing that
        contract."""
        return cls(_protego=Protego.parse(robots_text))

    def is_allowed(self, path: str) -> bool:
        return bool(self._protego.can_fetch(path, CRAWLER_PRODUCT_TOKEN))
