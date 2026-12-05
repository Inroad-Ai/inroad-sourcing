"""Y Combinator's company directory, read through the Algolia index its own
page queries. Pure: it builds URLs and parses what it is handed, and fetches
nothing.

The search key is not a constant. The /companies page embeds a secured,
search-only key (`window.AlgoliaOpts`) that expires within about a day, so it
is read from that page on every run. Algolia also refuses to return more than
1,000 hits for one query, so companies are read one batch at a time."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlencode

YC_HOST = "www.ycombinator.com"
COMPANIES_URL = f"https://{YC_HOST}/companies"
ALGOLIA_INDEX = "YCCompany_production"
MAX_HITS = 1000
MAX_HTML = 3_000_000

ATTRIBUTES = (
    "name,slug,website,one_liner,long_description,batch,status,isHiring,team_size,"
    "industry,industries,regions,tags,launched_at,all_locations"
)

_OPTS = re.compile(r"window\.AlgoliaOpts\s*=\s*(\{.*?\})\s*;", re.S)
_APP = re.compile(r"^[A-Za-z0-9]{6,20}$")
_KEY = re.compile(r"^[A-Za-z0-9+/=_-]{20,1000}$")
_BATCH = re.compile(r"^(Winter|Spring|Summer|Fall) (\d{4})$")
_SEASON_ORDER = {"Winter": 0, "Spring": 1, "Summer": 2, "Fall": 3}


class YcParseError(Exception):
    """A reply or page is not in the expected shape."""


@dataclass(frozen=True)
class YcCredentials:
    app: str
    key: str

    @property
    def host(self) -> str:
        return f"{self.app.lower()}-dsn.algolia.net"


@dataclass(frozen=True)
class YcCompany:
    slug: str
    name: str
    website: str | None
    one_liner: str | None
    long_description: str | None
    batch: str | None
    status: str | None
    is_hiring: bool
    team_size: int | None
    industry: str | None
    industries: list[str] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    launched_at: int | None = None
    location: str | None = None


def parse_credentials(body: bytes) -> YcCredentials:
    match = _OPTS.search(body[:MAX_HTML].decode("utf-8", errors="replace"))
    if match is None:
        raise YcParseError
    try:
        opts = json.loads(match.group(1))
    except ValueError as exc:
        raise YcParseError from exc
    app, key = opts.get("app"), opts.get("key")
    if not (isinstance(app, str) and _APP.match(app) and isinstance(key, str) and _KEY.match(key)):
        raise YcParseError
    return YcCredentials(app=app, key=key)


def _url(creds: YcCredentials, params: dict[str, str]) -> str:
    base = {
        "x-algolia-application-id": creds.app,
        "x-algolia-api-key": creds.key,
        "analytics": "false",
    }
    return f"https://{creds.host}/1/indexes/{ALGOLIA_INDEX}?{urlencode({**base, **params})}"


def facets_url(creds: YcCredentials) -> str:
    return _url(creds, {"hitsPerPage": "0", "facets": '["batch"]', "maxValuesPerFacet": "200"})


def batch_url(creds: YcCredentials, batch: str) -> str:
    if not (_BATCH.match(batch) or batch == "Unspecified"):
        raise ValueError("unexpected batch name")
    return _url(
        creds,
        {
            "hitsPerPage": str(MAX_HITS),
            "page": "0",
            "filters": f'batch:"{batch}"',
            "attributesToRetrieve": ATTRIBUTES,
            "attributesToHighlight": "",
            "attributesToSnippet": "",
        },
    )


def _object(body: bytes) -> dict:
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise YcParseError from exc
    if not isinstance(data, dict):
        raise YcParseError
    return data


def parse_facets(body: bytes) -> dict[str, int]:
    """batch name -> company count."""
    facets = _object(body).get("facets")
    batches = facets.get("batch") if isinstance(facets, dict) else None
    if not isinstance(batches, dict):
        raise YcParseError
    return {k: v for k, v in batches.items() if isinstance(v, int) and not isinstance(v, bool)}


def _text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_hits(body: bytes) -> tuple[list[YcCompany], int]:
    """(companies, nbHits). A hit without a slug or name is dropped."""
    data = _object(body)
    hits, total = data.get("hits"), data.get("nbHits")
    if not isinstance(hits, list) or not isinstance(total, int):
        raise YcParseError
    out: list[YcCompany] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        slug, name = _text(hit.get("slug")), _text(hit.get("name"))
        if not slug or not name:
            continue
        out.append(
            YcCompany(
                slug=slug,
                name=name,
                website=_text(hit.get("website")),
                one_liner=_text(hit.get("one_liner")),
                long_description=_text(hit.get("long_description")),
                batch=_text(hit.get("batch")),
                status=_text(hit.get("status")),
                is_hiring=hit.get("isHiring") is True,
                team_size=_int(hit.get("team_size")),
                industry=_text(hit.get("industry")),
                industries=_strings(hit.get("industries")),
                regions=_strings(hit.get("regions")),
                tags=_strings(hit.get("tags")),
                launched_at=_int(hit.get("launched_at")),
                location=_text(hit.get("all_locations")),
            )
        )
    return out, total


def batch_sort_key(batch: str) -> tuple[int, int]:
    match = _BATCH.match(batch)
    return (int(match.group(2)), _SEASON_ORDER[match.group(1)]) if match else (0, 0)


def newest_batches(batches: list[str], count: int) -> list[str]:
    return sorted(batches, key=batch_sort_key, reverse=True)[:count]
