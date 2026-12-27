"""Local places. The plan's categories are looked up in our copy of the
founder's city; a city, or a category, we don't have yet is read from
Overture Maps first and saved for the next search."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import exception_fields
from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.removed import REMOVED_CHAIN, REMOVED_CLOSED
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.db import places as places_db
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.steps.places.rules import drop_reasons, share, to_customer
from app.pipelines.founder_customers.steps.places.types import OvertureError, PlaceReader

logger = logging.getLogger(__name__)

NO_CITY_NOTE = "Local places were not searched, because they need a city and none is given."
TURNED_OFF_NOTE = "Local places were not searched, because place data is turned off."
CITY_UNKNOWN_NOTE = 'Local places were not searched in "{city}", because the city was not found.'
FAILED_NOTE = 'Local places in "{city}" could not be read this time.'
SAVED_ONLY_NOTE = (
    'New place data for "{city}" could not be read this time, so saved places were used.'
)
NONE_FOUND_NOTE = 'No local place of the right kind was found in "{city}".'
# Rows read for each one shown, so the name rules have places to drop.
SPARE_ROWS = 5

PlaceTypes = list[tuple[str, list[str]]]


class PlaceStage:
    name = "places"

    def __init__(
        self, reader: PlaceReader | None, sessions: Sessions | None, policy: CustomerSearchPolicy
    ) -> None:
        self._reader = reader
        self._sessions = sessions
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        entries = state.plan.customer_types if state.plan is not None else []
        planned = {entry.id: entry.place_categories for entry in entries}
        types = [
            (t.id, planned[t.id])
            for t in state.brief.customer_types
            if t.kind == "place" and planned.get(t.id)
        ]
        if not types or (state.plan is not None and not state.plan.is_on(searches.PLACES)):
            return
        if self._reader is None or self._sessions is None:
            state.notes.append(TURNED_OFF_NOTE)
            return
        cities = state.brief.where.cities[: self._policy.max_place_cities]
        if not cities:
            state.notes.append(NO_CITY_NOTE)
            return
        rank = 0
        for city in cities:
            try:
                found = await self._city(state, city, types, self._policy.max_places // len(cities))
            except (TimeoutError, OvertureError, SQLAlchemyError) as exc:
                logger.warning(
                    "customer_search.places_failed", extra={"extra_fields": exception_fields(exc)}
                )
                state.notes.append(FAILED_NOTE.format(city=city))
                continue
            for type_id, row in found:
                rank += 1
                state.customers.append(to_customer(type_id, row, city=city, rank=rank))

    async def _city(
        self, state: SearchState, city: str, types: PlaceTypes, limit: int
    ) -> list[tuple[str, places_db.PlaceRow]]:
        assert self._sessions is not None
        wanted = sorted({c for _, categories in types for c in categories})
        area_id = await self._ready(state, city, wanted)
        if area_id is None:
            state.notes.append(CITY_UNKNOWN_NOTE.format(city=city))
            return []
        exclude = state.brief.exclude
        drop_chains = "chains" in exclude.kinds
        async with self._sessions() as db:
            counts = await places_db.count(db, area_id=area_id, categories=wanted)
            lists = [
                (
                    type_id,
                    await places_db.best(
                        db,
                        area_id=area_id,
                        city=city,
                        categories=categories,
                        drop_chains=drop_chains,
                        limit=limit * SPARE_ROWS,
                    ),
                )
                for type_id, categories in types
            ]
        state.candidates_seen += counts.seen
        state.removed[REMOVED_CLOSED] += counts.closed
        if drop_chains:
            state.removed[REMOVED_CHAIN] += counts.chains
        dropped = drop_reasons(
            (row for _, rows in lists for row in rows),
            excluded_names=exclude.companies,
            competitor_names=[c.name for c in await state.known_competitors()],
            drop_government="government" in exclude.kinds,
        )
        state.removed.update(dropped.values())
        picked = share(
            [(type_id, [r for r in rows if r.id not in dropped]) for type_id, rows in lists], limit
        )
        if not picked:
            state.notes.append(NONE_FOUND_NOTE.format(city=city))
        return picked

    async def _ready(self, state: SearchState, city: str, wanted: list[str]) -> UUID | None:
        """The city's copy with every wanted category in it, or None when
        Overture has no such city. When Overture can't be read now, a copy
        that has some of them is better than nothing."""
        assert self._reader is not None and self._sessions is not None
        countries = list(state.brief.where.countries)
        fresh_after = datetime.now(UTC) - timedelta(days=self._policy.place_copy_days)
        async with self._sessions() as db:
            area = await places_db.find_area(db, city=city, countries=countries)
        have = area.categories if area is not None and area.loaded_at >= fresh_after else []
        missing = [c for c in wanted if c not in have]
        if area is not None and not missing:
            return area.id
        has_some = area is not None and bool(set(wanted) & set(area.categories))
        seconds = self._policy.places_top_up_seconds if has_some else self._policy.places_seconds
        # No session is open while Overture is read: it can take minutes.
        try:
            async with asyncio.timeout(seconds):
                # A city doesn't move: the saved centre spares a slow lookup.
                centre = places_db.centre_of(area) if area is not None else None
                centre = centre or await self._reader.city(city, countries)
                if centre is None:
                    return None
                places = await self._reader.places(centre, missing)
        except (TimeoutError, OvertureError) as exc:
            if area is None or not has_some:
                raise
            logger.warning(
                "customer_search.places_saved_only", extra={"extra_fields": exception_fields(exc)}
            )
            state.notes.append(SAVED_ONLY_NOTE.format(city=city))
            return area.id
        state.usage["places_read"] = state.usage.get("places_read", 0) + len(places)
        async with self._sessions() as db:
            area_id = await places_db.store_places(
                db, centre=centre, categories=missing, places=places, fresh_after=fresh_after
            )
            await db.commit()
        return area_id
