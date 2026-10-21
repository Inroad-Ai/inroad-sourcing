"""GDELT DOC 2.0 `artlist` query building and response parsing (PR #7
Stage 4). Pure. GDELT is a third-party *index*: a record is its metadata
about an article (headline, URL, publisher domain, the time GDELT saw it),
never the article. Nothing here fetches anything, and no URL in a record is
ever requested.

Only documented, verified behavior is relied on: `mode=artlist`,
`format=json`, `maxrecords` (<= 250), `sort=datedesc`, quoted phrases,
`(a OR b)`, and `sourcelang:`. The default search window (the last three
months) is used as is; no undocumented parameter is sent.

An empty or non-JSON body is an error, not "no news": GDELT answers some
query problems with a plain-text message and status 200, and a failed
search must never read as an empty result."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

GDELT_HOST = "api.gdeltproject.org"
DOC_API = f"https://{GDELT_HOST}/api/v2/doc/doc"
MAX_QUERY_NAMES = 3
# Names are used verbatim inside a quoted phrase: letters, digits, spaces
# and a few name punctuation marks only; 4-60 characters (GDELT refuses
# very short phrases, and a short name is ambiguous anyway).
_QUERY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &.'-]{2,58}[A-Za-z0-9.]$")
_SEEN_FORMAT = "%Y%m%dT%H%M%SZ"


class GdeltParseError(Exception):
    pass


@dataclass(frozen=True)
class GdeltRecord:
    url: str
    title: str
    seen_at: datetime | None  # when GDELT saw it - not a publication date
    domain: str | None
    language: str | None


@dataclass(frozen=True)
class ParsedArtlist:
    records: list[GdeltRecord]
    malformed: int


def query_names(names: list[str] | tuple[str, ...]) -> list[str]:
    """The names safe and distinctive enough to quote in a query."""
    picked: list[str] = []
    for name in names:
        clean = " ".join(name.split())
        if _QUERY_NAME.match(clean) and clean.lower() not in {p.lower() for p in picked}:
            picked.append(clean)
    return picked[:MAX_QUERY_NAMES]


def build_query(names: list[str] | tuple[str, ...]) -> str | None:
    picked = query_names(names)
    if not picked:
        return None
    phrases = [f'"{name}"' for name in picked]
    core = phrases[0] if len(phrases) == 1 else f"({' OR '.join(phrases)})"
    return f"{core} sourcelang:english"


def artlist_url(query: str, *, max_records: int) -> str:
    if not 1 <= max_records <= 250:
        raise ValueError("GDELT maxrecords is 1..250")
    params = {
        "query": query,
        "mode": "artlist",
        "format": "json",
        "maxrecords": str(max_records),
        "sort": "datedesc",
    }
    return f"{DOC_API}?{urlencode(params)}"


def parse_artlist(body: bytes, *, max_records: int) -> ParsedArtlist:
    if not body.strip():
        raise GdeltParseError("empty response")
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise GdeltParseError("not JSON") from exc
    if not isinstance(payload, dict):
        raise GdeltParseError("not an object")
    articles = payload.get("articles", [])  # {} is GDELT's "no results"
    if not isinstance(articles, list):
        raise GdeltParseError("articles is not a list")

    records: list[GdeltRecord] = []
    malformed = 0
    for raw in articles[:max_records]:
        record = _record(raw)
        if record is None:
            malformed += 1
        else:
            records.append(record)
    return ParsedArtlist(records=records, malformed=malformed)


def parse_seen(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.strptime(raw.strip(), _SEEN_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _record(raw: Any) -> GdeltRecord | None:
    if not isinstance(raw, dict):
        return None
    url, title = raw.get("url"), raw.get("title")
    if (
        not isinstance(url, str)
        or not isinstance(title, str)
        or not url.strip()
        or not title.strip()
    ):
        return None
    domain = raw.get("domain")
    language = raw.get("language")
    return GdeltRecord(
        url=url.strip(),
        title=" ".join(title.split()),
        seen_at=parse_seen(raw.get("seendate")),
        domain=domain if isinstance(domain, str) else None,
        language=language if isinstance(language, str) else None,
    )
