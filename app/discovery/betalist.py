"""BetaList's home page, read as HTML. Pure: it parses what it is handed and
fetches nothing. Only the "New today" and "Yesterday" shelves are read; the
"Boosted" (paid) and "Popular" shelves are not new launches."""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

BETALIST_HOST = "betalist.com"
HOME_URL = f"https://{BETALIST_HOST}/"
SHELVES = ("shelf-new-today", "shelf-yesterday")
MAX_HTML = 3_000_000

_SHELF_START = re.compile(r'id="(shelf-[a-z0-9-]+)"')
_ROW = re.compile(
    r'<a\b[^>]*\bhref="/startups/([a-z0-9][a-z0-9-]{0,80})"[^>]*>([^<]{1,200})</a>'
    r"(?:(?!<a\b).){0,600}?<p\b[^>]*>([^<]{0,400})</p>",
    re.S,
)


class BetalistParseError(Exception):
    """The page has none of the expected shelves."""


@dataclass(frozen=True)
class BetalistStartup:
    slug: str
    name: str
    tagline: str | None


def visit_url(slug: str) -> str:
    return f"https://{BETALIST_HOST}/startups/{slug}/visit"


def _shelves(page: str) -> dict[str, str]:
    marks = [(m.group(1), m.start()) for m in _SHELF_START.finditer(page)]
    out: dict[str, str] = {}
    for i, (shelf_id, start) in enumerate(marks):
        end = marks[i + 1][1] if i + 1 < len(marks) else len(page)
        out[shelf_id] = page[start:end]
    return out


def parse_listing(body: bytes) -> list[BetalistStartup]:
    """Startups in page order, once each. A page without the shelves is a
    layout change, so it raises instead of returning an empty list."""
    page = body[:MAX_HTML].decode("utf-8", errors="replace")
    shelves = _shelves(page)
    found = [s for s in SHELVES if s in shelves]
    if not found:
        raise BetalistParseError
    seen: dict[str, BetalistStartup] = {}
    for shelf_id in found:
        for slug, name, tagline in _ROW.findall(shelves[shelf_id]):
            name = html_lib.unescape(name).strip()
            if not name or slug in seen:
                continue
            seen[slug] = BetalistStartup(
                slug=slug, name=name, tagline=html_lib.unescape(tagline).strip() or None
            )
    return list(seen.values())


def is_betalist_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == BETALIST_HOST or host.endswith("." + BETALIST_HOST)
