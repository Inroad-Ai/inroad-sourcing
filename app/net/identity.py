"""Single source of truth for this crawler's identity. The HTTP
User-Agent header SafeFetcher sends and the robots.txt user-agent token
RobotsPolicy matches against must be derived from the same value - never
let these drift so the crawler claims one identity for its HTTP traffic
and another for robots policy evaluation."""

from __future__ import annotations

CRAWLER_PRODUCT_TOKEN = "IntroLeeSourcingBot"
# The page a site owner lands on from their logs: what the bot is and how it behaves.
CRAWLER_INFO_URL = "https://github.com/IntroLee-Ai/introlee-sourcing#crawling-and-data-policy"
CRAWLER_USER_AGENT = f"{CRAWLER_PRODUCT_TOKEN}/1.0 (+{CRAWLER_INFO_URL})"
