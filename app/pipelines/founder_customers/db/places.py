"""Cities copied from Overture Maps and the places in them."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Text, and_, any_, case, cast, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.pipelines.founder_customers.models.place import Place, PlaceArea
from app.pipelines.founder_customers.steps.places.sites import own_site
from app.pipelines.founder_customers.steps.places.types import CityCentre, OverturePlace

# 13 columns a row, far under Postgres's 32,767 bound parameters.
INSERT_BATCH = 2000
# This many places in one city with the same name, or the same website of
# their own, are a chain, whatever Overture says.
CHAIN_COUNT = 3
CLOSED = ("permanently_closed", "temporarily_closed")


def city_key(city: str) -> str:
    return " ".join(city.split()).lower()


async def find_area(db: AsyncSession, *, city: str, countries: Sequence[str]) -> PlaceArea | None:
    return await db.scalar(
        select(PlaceArea)
        .where(PlaceArea.city_key == city_key(city), PlaceArea.country.in_(countries))
        .order_by(PlaceArea.population.desc().nulls_last())
        .limit(1)
    )


def centre_of(area: PlaceArea) -> CityCentre:
    return CityCentre(area.name, area.country, area.latitude, area.longitude, area.population)


async def store_places(
    db: AsyncSession,
    *,
    centre: CityCentre,
    categories: Sequence[str],
    places: Sequence[OverturePlace],
    fresh_after: datetime,
) -> UUID:
    """Adds the categories just read to the city's copy, in the caller's
    transaction. A copy older than `fresh_after` is replaced."""
    # The upsert locks the city's row, so two searches loading it take turns.
    area_id = await db.scalar(
        insert(PlaceArea)
        .values(
            country=centre.country,
            city_key=city_key(centre.name),
            name=centre.name,
            latitude=centre.latitude,
            longitude=centre.longitude,
            population=centre.population,
            categories=[],
        )
        .on_conflict_do_update(constraint="place_areas_city_key", set_={"name": centre.name})
        .returning(PlaceArea.id)
    )
    area = await db.get_one(PlaceArea, area_id, populate_existing=True)
    if area.loaded_at < fresh_after:
        await db.execute(delete(Place).where(Place.area_id == area.id))
        area.categories = []
        area.loaded_at = datetime.now(UTC)
    rows = [
        dict(
            area_id=area.id,
            overture_id=p.id,
            name=p.name,
            category=p.category,
            categories=list(p.categories),
            confidence=p.confidence,
            brand=p.brand,
            status=p.status,
            website=p.website,
            site=own_site(p.website),
            phone=p.phone,
            address=p.address,
            locality=p.locality,
        )
        for p in places
    ]
    for start in range(0, len(rows), INSERT_BATCH):
        await db.execute(
            insert(Place).values(rows[start : start + INSERT_BATCH]).on_conflict_do_nothing()
        )
    area.categories = sorted({*area.categories, *categories})
    await db.flush()
    return area.id


@dataclass(frozen=True)
class PlaceRow:
    id: str
    name: str
    category: str
    website: str | None
    site: str | None
    phone: str | None
    address: str | None
    locality: str | None


@dataclass(frozen=True)
class PlaceCounts:
    seen: int
    closed: int
    chains: int


def _found(area_id: UUID, categories: Sequence[str]):
    same_name = func.count().over(partition_by=func.lower(Place.name))
    same_site = func.count().over(partition_by=Place.site)
    return (
        select(
            Place,
            or_(
                Place.brand.is_not(None),
                same_name >= CHAIN_COUNT,
                and_(Place.site.is_not(None), same_site >= CHAIN_COUNT),
            ).label("chain"),
            func.coalesce(Place.status.in_(CLOSED), False).label("closed"),
        )
        .where(Place.area_id == area_id, Place.categories.overlap(list(categories)))
        .subquery()
    )


async def count(db: AsyncSession, *, area_id: UUID, categories: Sequence[str]) -> PlaceCounts:
    found = _found(area_id, categories)
    row = (
        await db.execute(
            select(
                func.count(),
                func.count().filter(found.c.closed),
                func.count().filter(~found.c.closed, found.c.chain),
            ).select_from(found)
        )
    ).one()
    return PlaceCounts(*row)


async def best(
    db: AsyncSession,
    *,
    area_id: UUID,
    city: str,
    categories: Sequence[str],
    drop_chains: bool,
    limit: int,
) -> list[PlaceRow]:
    """Open places in the categories, best first: in the city itself, with a
    website of their own, with a phone. Among equals the categories take
    turns, in the plan's order, each led by the places Overture is surest of."""
    c = _found(area_id, categories).c
    points = (
        # More than a website and a phone together: the founder named the city.
        case((func.lower(c.locality) == city_key(city), 4), else_=0)
        + case((c.site.is_not(None), 2), else_=0)
        + case((c.phone.is_not(None), 1), else_=0)
    )
    # The first of the plan's categories the place is in.
    kind = case(
        *((cast(category, Text) == any_(c.categories), i) for i, category in enumerate(categories)),
        else_=len(categories),
    )
    found = select(c, points.label("points"), kind.label("kind")).where(~c.closed)
    if drop_chains:
        found = found.where(~c.chain)
    c = found.subquery().c
    turn = func.row_number().over(
        partition_by=(c.points, c.kind), order_by=(c.confidence.desc(), c.overture_id)
    )
    query = (
        select(c.overture_id, c.name, c.category, c.website, c.site, c.phone, c.address, c.locality)
        .order_by(c.points.desc(), turn, c.kind)
        .limit(limit)
    )
    return [PlaceRow(*row) for row in await db.execute(query)]
