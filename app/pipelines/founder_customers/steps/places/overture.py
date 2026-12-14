"""Overture Maps' place files, read in place with DuckDB. DuckDB opens its
own connections, so this is the one reader that doesn't go through
SafeFetcher: the bucket is a constant, the release is checked against a
fixed pattern, and nothing from a brief ever becomes part of a path. City
names, countries and categories are bound parameters.

DuckDB blocks, so a query runs in a thread; a cancelled or timed-out search
interrupts it."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Sequence
from typing import Any

import duckdb

from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.steps.places.types import (
    KM_PER_DEGREE,
    CityCentre,
    OvertureError,
    OverturePlace,
    radius_km,
)

CATALOG_HOST = "stac.overturemaps.org"
CATALOG_URL = f"https://{CATALOG_HOST}/catalog.json"
BUCKET = "s3://overturemaps-us-west-2/release"
REGION = "us-west-2"
MEMORY_LIMIT = "1GB"
THREADS = 4
# London has about 30,000 restaurants, the largest single category seen.
MAX_PLACES = 60_000

_RELEASE = re.compile(r"\d{4}-\d{2}-\d{2}\.\d+")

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
FROM read_parquet('{source}')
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

    async def release(self) -> str:
        if self._release is None:
            response = await self._fetcher.fetch(
                CATALOG_URL,
                budget=JobBoardBudget(self._policy),
                allowed_hosts=frozenset({CATALOG_HOST}),
                accept_content_types=("application/json",),
            )
            if not response.is_success:
                raise OvertureError("catalog_unavailable")
            self._release = latest_release(response.body)
        return self._release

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
        source = f"{BUCKET}/{await self.release()}/theme=places/type=place/*"
        km = radius_km(centre.population)
        # A degree of longitude is shorter away from the equator.
        shrink = max(0.05, math.cos(math.radians(centre.latitude)))
        lat, lon = km / KM_PER_DEGREE, km / KM_PER_DEGREE / shrink
        rows = await self._query(
            _PLACES_SQL.format(source=source, km=KM_PER_DEGREE, limit=MAX_PLACES),
            [
                centre.longitude - lon,
                centre.longitude + lon,
                centre.latitude - lat,
                centre.latitude + lat,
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
            return await asyncio.to_thread(run)
        except asyncio.CancelledError:
            for con in opened:
                con.interrupt()
            raise
        except duckdb.Error as exc:
            raise OvertureError(type(exc).__name__) from None

    async def aclose(self) -> None:
        await self._fetcher.aclose()
