"""Overture Maps' place files, read in place with DuckDB. DuckDB opens its
own connections, so this is the one reader that doesn't go through
SafeFetcher: the bucket is a constant, the release and file names are checked
against fixed patterns, and nothing from a brief ever becomes part of a path. City
names, countries and categories are bound parameters.

DuckDB blocks, so a query runs in a thread; a cancelled or timed-out search
interrupts it."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import duckdb

from app.core.logging import exception_fields
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.net.fetcher import FetchError, SafeFetcher
from app.net.ssrf import UnsafeURLError
from app.pipelines.founder_customers.steps.places.types import (
    KM_PER_DEGREE,
    CityCentre,
    OvertureError,
    OverturePlace,
    radius_km,
)

logger = logging.getLogger(__name__)

CATALOG_HOST = "stac.overturemaps.org"
CATALOG_URL = f"https://{CATALOG_HOST}/catalog.json"
# Says which area each place file covers. Opening every file only to find out
# takes 40 seconds; a city is in one or two of them.
FILES_URL = f"https://{CATALOG_HOST}/{{release}}/places/place/collection.json"
MAX_PLACE_FILES = 64
BUCKET = "s3://overturemaps-us-west-2/release"
REGION = "us-west-2"
# The server has 4 GB for every service. Leeds and London each read fine within
# this (1 Jan 2027).
MEMORY_LIMIT = "256MB"
THREADS = 2
# London has about 30,000 restaurants, the largest single category seen.
MAX_PLACES = 60_000

# The worker runs several searches at once, each with its own reader and every
# query with its own MEMORY_LIMIT, so all of them take turns here.
_one_read = asyncio.Semaphore(1)

_RELEASE = re.compile(r"\d{4}-\d{2}-\d{2}\.\d+")
_FILE = re.compile(r"part-[0-9a-z-]+(?:\.zstd)?\.parquet")

_CITY_SQL = """
SELECT country, bbox.ymin, bbox.xmin, population
FROM read_parquet('{source}')
WHERE country IN (SELECT unnest(?::VARCHAR[]))
  AND subtype = 'locality'
  AND (lower(names.primary) = ? OR lower(names.common['en']) = ?)
ORDER BY population DESC NULLS LAST
LIMIT 1
"""

_PLACES_SQL = """
SELECT id, names.primary, taxonomy.primary, taxonomy.hierarchy, confidence,
       brand.names.primary, operating_status, websites[1], phones[1],
       addresses[1].freeform, addresses[1].locality
FROM read_parquet({source})
WHERE bbox.xmin BETWEEN ? AND ? AND bbox.ymin BETWEEN ? AND ?
  AND list_has_any(taxonomy.hierarchy, ?::VARCHAR[])
  AND names.primary IS NOT NULL
  AND (addresses[1].country IS NULL OR addresses[1].country = ?)
  AND pow((bbox.ymin - ?) * {km}, 2) + pow((bbox.xmin - ?) * {km} * ?, 2) <= ?
LIMIT {limit}
"""


def latest_release(catalog: bytes) -> str:
    try:
        release = json.loads(catalog)["latest"]
    except (ValueError, KeyError, TypeError):
        raise OvertureError("catalog_unreadable") from None
    if not isinstance(release, str) or not _RELEASE.fullmatch(release):
        raise OvertureError("catalog_unreadable")
    return release


@dataclass(frozen=True)
class PlaceFile:
    name: str
    # West, south, east, north.
    box: tuple[float, float, float, float]


def file_links(collection: bytes, release: str) -> list[str]:
    """The catalogue's page for each place file."""
    try:
        links = [e["href"] for e in json.loads(collection)["links"] if e["rel"] == "item"]
    except (ValueError, KeyError, TypeError):
        raise OvertureError("files_unreadable") from None
    ours = f"https://{CATALOG_HOST}/{release}/places/place/"
    if not 0 < len(links) <= MAX_PLACE_FILES or not all(str(e).startswith(ours) for e in links):
        raise OvertureError("files_unreadable")
    return links


def place_file(item: bytes) -> PlaceFile:
    try:
        data = json.loads(item)
        west, south, east, north = (float(edge) for edge in data["bbox"])
        name = data["assets"]["aws"]["href"].rsplit("/", 1)[-1]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise OvertureError("files_unreadable") from None
    if not _FILE.fullmatch(name):
        raise OvertureError("files_unreadable")
    return PlaceFile(name, (west, south, east, north))


def files_over(
    files: Sequence[PlaceFile], west: float, south: float, east: float, north: float
) -> list[str]:
    return [
        f.name
        for f in files
        if f.box[0] <= east and f.box[2] >= west and f.box[1] <= north and f.box[3] >= south
    ]


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs;")
    con.execute(f"SET s3_region='{REGION}'; SET memory_limit='{MEMORY_LIMIT}'")
    con.execute(f"SET threads={THREADS}")
    return con


class OvertureReader:
    def __init__(self, fetcher: SafeFetcher, policy: JobBoardPolicy) -> None:
        self._fetcher = fetcher
        self._policy = policy
        self._release: str | None = None
        self._files: list[PlaceFile] = []

    async def _catalog(self, url: str) -> bytes:
        response = await self._fetcher.fetch(
            url,
            budget=JobBoardBudget(self._policy),
            allowed_hosts=frozenset({CATALOG_HOST}),
            accept_content_types=("application/json", "application/geo+json"),
        )
        if not response.is_success:
            raise OvertureError("catalog_unavailable")
        return response.body

    async def release(self) -> str:
        if self._release is None:
            self._release = latest_release(await self._catalog(CATALOG_URL))
        return self._release

    async def _source(self, west: float, south: float, east: float, north: float) -> str:
        """The place files that cover the box, or all of them when the
        catalogue can't say: slower, but the same places."""
        release = await self.release()
        folder = f"{BUCKET}/{release}/theme=places/type=place"
        try:
            if not self._files:
                links = file_links(await self._catalog(FILES_URL.format(release=release)), release)
                items = await asyncio.gather(*(self._catalog(link) for link in links))
                self._files = [place_file(item) for item in items]
        except (OvertureError, FetchError, UnsafeURLError) as exc:
            logger.warning(
                "customer_search.place_files_unknown", extra={"extra_fields": exception_fields(exc)}
            )
        names = files_over(self._files, west, south, east, north) or ["*"]
        return "[" + ", ".join(f"'{folder}/{name}'" for name in names) + "]"

    async def city(self, name: str, countries: Sequence[str]) -> CityCentre | None:
        """The most populous place of that name in the countries."""
        source = f"{BUCKET}/{await self.release()}/theme=divisions/type=division/*"
        name = " ".join(name.split())
        rows = await self._query(
            _CITY_SQL.format(source=source), [list(countries), name.lower(), name.lower()]
        )
        if not rows:
            return None
        country, latitude, longitude, population = rows[0]
        return CityCentre(name, country, latitude, longitude, population)

    async def places(self, centre: CityCentre, categories: Sequence[str]) -> list[OverturePlace]:
        km = radius_km(centre.population)
        # A degree of longitude is shorter away from the equator.
        shrink = max(0.05, math.cos(math.radians(centre.latitude)))
        lat, lon = km / KM_PER_DEGREE, km / KM_PER_DEGREE / shrink
        west, east = centre.longitude - lon, centre.longitude + lon
        south, north = centre.latitude - lat, centre.latitude + lat
        source = await self._source(west, south, east, north)
        rows = await self._query(
            _PLACES_SQL.format(source=source, km=KM_PER_DEGREE, limit=MAX_PLACES),
            [
                west,
                east,
                south,
                north,
                list(categories),
                centre.country,
                centre.latitude,
                centre.longitude,
                shrink,
                km * km,
            ],
        )
        return [
            OverturePlace(
                id=r[0],
                name=r[1],
                category=r[2],
                categories=tuple(r[3] or (r[2],)),
                confidence=float(r[4] or 0.0),
                brand=r[5],
                status=r[6],
                website=r[7],
                phone=r[8],
                address=r[9],
                locality=r[10],
            )
            for r in rows
        ]

    async def _query(self, sql: str, params: list[Any]) -> list[tuple]:
        opened: list[duckdb.DuckDBPyConnection] = []

        def run() -> list[tuple]:
            con = _connect()
            opened.append(con)
            try:
                return con.execute(sql, params).fetchall()
            finally:
                con.close()

        try:
            async with _one_read:
                return await asyncio.to_thread(run)
        except asyncio.CancelledError:
            for con in opened:
                con.interrupt()
            raise
        except duckdb.Error as exc:
            raise OvertureError(type(exc).__name__) from None

    async def aclose(self) -> None:
        await self._fetcher.aclose()
