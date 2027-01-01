"""Local places, and companies that are customers because of their trade
(accounting firms, schools): places become customers, companies become leads
that the one list step merges with the other searches'. The plan's categories
are looked up in our copy of the founder's city; a city, or a category, we
don't have yet is read from Overture Maps first and saved for the next search."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import exception_fields
from app.pipelines.founder_customers.core import early, searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.removed import REMOVED_CHAIN, REMOVED_CLOSED
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.db import places as places_db
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor
from app.pipelines.founder_customers.steps.places.rules import (
    drop_reasons,
    share,
    to_customer,
    to_lead,
)
from app.pipelines.founder_customers.steps.places.types import OvertureError, PlaceReader
from app.pipelines.founder_customers.steps.places.web import WebPlaces

logger = logging.getLogger(__name__)

NO_CITY_NOTE = "Local places were not searched, because they need a city and none is given."
TURNED_OFF_NOTE = "The local places map was not used, because it is turned off."
CITY_UNKNOWN_NOTE = 'The local places map has no city called "{city}".'
FAILED_NOTE = 'Local places in "{city}" could not be read this time.'
SAVED_ONLY_NOTE = (
    'New place data for "{city}" could not be read this time, so saved places were used.'
)
NONE_FOUND_NOTE = 'The local places map has no place of the right kind in "{city}".'
CITIES_NOTE = "You named no city, so local businesses were looked for in {cities}."
# Rows read for each one shown, so the name rules have places to drop.
SPARE_ROWS = 5

PlaceTypes = list[tuple[str, list[str]]]
Picked = list[tuple[str, places_db.PlaceRow]]
Rows = list[tuple[str, list[places_db.PlaceRow]]]


class PlaceStage:
    name = "places"

    def __init__(
        self,
        reader: PlaceReader | None,
        sessions: Sessions | None,
        policy: CustomerSearchPolicy,
        web: WebPlaces | None = None,
    ) -> None:
        self._reader = reader
        self._sessions = sessions
        self._policy = policy
        self._web = web

    async def run(self, state: SearchState) -> None:
        await self._from_map(state)
        found = {c.customer_type for c in state.customers}
        missing = [t for t in state.brief.customer_types if t.kind == "place" and t.id not in found]
        if missing and self._web is not None:
            if cities := self._cities(state):
                await self._web.find(state, missing, cities)
            elif NO_CITY_NOTE not in state.notes:
                state.notes.append(NO_CITY_NOTE)

    def _cities(self, state: SearchState) -> list[str]:
        planned = state.plan.cities if state.plan is not None else []
        return (state.brief.where.cities or planned)[: self._policy.max_place_cities]

    async def _from_map(self, state: SearchState) -> None:
        entries = state.plan.customer_types if state.plan is not None else []
        planned = {entry.id: entry.place_categories for entry in entries}
        types, trades = (
            [
                (t.id, planned[t.id])
                for t in state.brief.customer_types
                if t.kind == kind and planned.get(t.id)
            ]
            for kind in ("place", "company")
        )
        if not (types or trades) or (
            state.plan is not None and not state.plan.is_on(searches.PLACES)
        ):
            return
        if self._reader is None or self._sessions is None:
            state.notes.append(TURNED_OFF_NOTE)
            return
        cities = self._cities(state)
        if not cities:
            state.notes.append(NO_CITY_NOTE)
            return
        if not state.brief.where.cities:
            state.notes.append(CITIES_NOTE.format(cities=" and ".join(cities)))
        answers = await asyncio.gather(
            *(
                self._city(state, index, city, types, trades, len(cities))
                for index, city in enumerate(cities)
            ),
            return_exceptions=True,
        )
        rank = 0
        for city, answer in zip(cities, answers, strict=True):
            if isinstance(answer, BaseException):
                if not isinstance(answer, TimeoutError | OvertureError | SQLAlchemyError):
                    raise answer
                logger.warning(
                    "customer_search.places_failed",
                    extra={"extra_fields": exception_fields(answer)},
                )
                state.notes.append(FAILED_NOTE.format(city=city))
                continue
            found, companies = answer
            for type_id, row in found:
                rank += 1
                state.customers.append(to_customer(type_id, row, city=city, rank=rank))
            state.leads += [to_lead(type_id, row, city=city) for type_id, row in companies]

    async def _city(
        self,
        state: SearchState,
        index: int,
        city: str,
        types: PlaceTypes,
        trades: PlaceTypes,
        cities: int,
    ) -> tuple[Picked, Picked]:
        """The places, and the companies of a trade."""
        wanted = sorted({c for _, categories in types + trades for c in categories})
        area_id = await self._ready(state, city, wanted)
        if area_id is None:
            state.notes.append(CITY_UNKNOWN_NOTE.format(city=city))
            return [], []
        place_limit = self._policy.max_places // cities
        trade_limit = self._policy.max_trade_companies // cities
        place_rows = await self._rows(state, city, area_id, types, place_limit)
        trade_rows = await self._rows(state, city, area_id, trades, trade_limit)
        # Shown while the competitors are still being found: the list below is
        # filtered by them, and the early list drops one that turns out to be one.
        await self._show_early(
            state,
            index,
            city,
            self._choose(state, place_rows, place_limit, state.competitors),
            self._choose(state, trade_rows, trade_limit, state.competitors, with_site=True),
        )
        competitors = await state.known_competitors() if types or trades else []
        places = self._choose(state, place_rows, place_limit, competitors, count=True)
        companies = self._choose(
            state, trade_rows, trade_limit, competitors, with_site=True, count=True
        )
        # The one list step counts the leads it is given.
        state.candidates_seen -= len(companies)
        if not places and not companies:
            state.notes.append(NONE_FOUND_NOTE.format(city=city))
        return places, companies

    async def _rows(
        self, state: SearchState, city: str, area_id: UUID, types: PlaceTypes, limit: int
    ) -> Rows:
        """The city's best rows of each type, and what it holds, counted."""
        assert self._sessions is not None
        if not types:
            return []
        wanted = sorted({c for _, categories in types for c in categories})
        drop_chains = "chains" in state.brief.exclude.kinds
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
        return lists

    def _choose(
        self,
        state: SearchState,
        lists: Rows,
        limit: int,
        competitors: list[FoundCompetitor],
        *,
        with_site: bool = False,
        count: bool = False,
    ) -> Picked:
        """The best of each type in turn. `with_site`: a company's size and
        people are read from its website, so one without can't be checked.
        `count`: record what was removed, for the final list only."""
        exclude = state.brief.exclude
        dropped = drop_reasons(
            (row for _, rows in lists for row in rows),
            excluded_names=exclude.companies,
            competitor_names=[c.name for c in competitors],
            drop_government="government" in exclude.kinds,
        )
        if count:
            state.removed.update(dropped.values())
        return share(
            [
                (type_id, [r for r in rows if r.id not in dropped and (r.site or not with_site)])
                for type_id, rows in lists
            ],
            limit,
        )

    async def _show_early(
        self, state: SearchState, index: int, city: str, places: Picked, companies: Picked
    ) -> None:
        await early.places_read(
            state,
            index,
            [
                to_customer(type_id, row, city=city, rank=rank)
                for rank, (type_id, row) in enumerate(places, start=1)
            ],
            [to_lead(type_id, row, city=city) for type_id, row in companies],
        )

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
