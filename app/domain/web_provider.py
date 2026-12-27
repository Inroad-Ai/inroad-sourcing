"""Pure types shared by every web search and page-reading provider (Olostep,
Firecrawl, Tavily). Each journey keeps its own queries and parsing; only the
provider, its keys and these errors are shared. The clients are in app/net/,
the pool that picks a provider and a key is app/net/web_access.py.

No httpx here."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


class WebError(Exception):
    """Messages carry a status or reason at most, never response bodies."""


class WebUnavailable(WebError):
    """The provider is down, slow, refused by its gate, or out of credits."""


class WebOutOfCredits(WebUnavailable):
    """This key has no credits left: the next key or provider may still work."""


class WebRejected(WebError):
    """The request or the answer was unusable (a bad URL, an empty page)."""


class WebAuthError(WebError):
    """No key, or the provider refused the key."""


class WebBudgetExceeded(WebError):
    """The run's own call budget is spent: nothing more is sent."""


class WebCallBudget:
    """Per-run ceiling on billable provider requests, across every provider.
    Reserved before each request, retries included, so a refused call is
    never sent."""

    def __init__(self, max_calls: int) -> None:
        if max_calls < 0:
            raise ValueError("max_calls must not be negative")
        self.max_calls = max_calls
        self.calls = 0

    def reserve(self) -> None:
        if self.calls >= self.max_calls:
            raise WebBudgetExceeded(f"run web budget of {self.max_calls} spent")
        self.calls += 1

    def release(self) -> None:
        """Give back one call the provider refused for its key: it was not billed."""
        if self.calls > 0:
            self.calls -= 1

    @property
    def remaining(self) -> int:
        return self.max_calls - self.calls


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str | None = None
    # The result's snippet. Data only: never fetched, never trusted.
    description: str | None = None


def key_id(key: str) -> str:
    """A short, stable name for a key in logs and Redis. Never the key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
