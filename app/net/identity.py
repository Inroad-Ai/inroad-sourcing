"""Single source of truth for this crawler's identity. The HTTP
User-Agent header SafeFetcher sends and the robots.txt user-agent token
RobotsPolicy matches against must be derived from the same value - never
let these drift so the crawler claims one identity for its HTTP traffic
and another for robots policy evaluation."""

from __future__ import annotations

CRAWLER_PRODUCT_TOKEN = "InroadSourcingBot"
CRAWLER_USER_AGENT = f"{CRAWLER_PRODUCT_TOKEN}/1.0 (+https://inroad.ai/bot)"
