"""Page-level robots directives from `<meta name="robots">` and the
`X-Robots-Tag` response header, combined.

Header syntax (as the major crawlers document it): a value is either a
directive list that applies to every crawler ("noindex, nofollow"), or
"<user-agent>: <directives>" that applies only to that crawler
("googlebot: noindex"). A few directives carry their own colon
("unavailable_after: 2026-01-01", "max-snippet: 0") and are not user
agents. Directives addressed to another crawler are ignored; ours and the
untargeted ones apply.

Combining is a union: a restriction from either place wins, so a header
`noarchive` is honoured even when the page's meta says "index, follow",
and vice versa."""

from __future__ import annotations

from collections.abc import Iterable

from app.net.identity import CRAWLER_PRODUCT_TOKEN

# Skip the item entirely: don't index it, keep it, or quote it.
SKIP_DIRECTIVES = frozenset({"noindex", "noarchive", "nosnippet", "none"})
# Don't follow the page's links (a listing page's article links).
NOFOLLOW_DIRECTIVES = frozenset({"nofollow", "none"})

_VALUE_DIRECTIVES = frozenset(
    {"unavailable_after", "max-snippet", "max-image-preview", "max-video-preview"}
)
_OUR_AGENT = CRAWLER_PRODUCT_TOKEN.lower()


def from_header(values: Iterable[str]) -> frozenset[str]:
    found: set[str] = set()
    for value in values:
        head, sep, rest = value.partition(":")
        agent = head.strip().lower()
        if sep and agent and agent not in _VALUE_DIRECTIVES and " " not in agent:
            if agent != _OUR_AGENT:
                continue  # addressed to another crawler
            value = rest
        found.update(_directives(value))
    return frozenset(found)


def _directives(value: str) -> set[str]:
    names = set()
    for part in value.split(","):
        name = part.split(":", 1)[0].strip().lower()
        if name:
            names.add(name)
    return names
