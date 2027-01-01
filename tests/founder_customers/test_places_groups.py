"""Customer search: local places, communities and people, and the
stage that runs every kind together."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.core.settings import Settings
from app.domain.llm import LLMRateLimitError, LLMStructuredResult
from app.domain.olostep import OlostepCallBudget, SearchHit
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.db import places as places_db
from app.pipelines.founder_customers.models.place import Place, PlaceArea
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCustomer,
)
from app.pipelines.founder_customers.schemas.groups import GroupPick
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.shared.ranking import in_turns
from app.pipelines.founder_customers.shared.result_items import ResultItem
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.leads import Lead
from app.pipelines.founder_customers.steps.gather import stage as gather
from app.pipelines.founder_customers.steps.gather.stage import GatherStage
from app.pipelines.founder_customers.steps.groups import stage as groups
from app.pipelines.founder_customers.steps.groups.rules import allowed_results, groups_from_picks
from app.pipelines.founder_customers.steps.groups.stage import GroupStage
from app.pipelines.founder_customers.steps.one_list.stage import OneListStage
from app.pipelines.founder_customers.steps.places import overture
from app.pipelines.founder_customers.steps.places import stage as places
from app.pipelines.founder_customers.steps.places import web as web_places
from app.pipelines.founder_customers.steps.places.overture import (
    OvertureReader,
    PlaceFile,
    file_links,
    files_over,
    latest_release,
    place_file,
)
from app.pipelines.founder_customers.steps.places.stage import PlaceStage
from app.pipelines.founder_customers.steps.places.types import (
    CityCentre,
    OvertureError,
    OverturePlace,
    radius_km,
)
from app.pipelines.founder_customers.steps.places.web import WebPlaces
from app.pipelines.founder_customers.steps.plan import place_categories
from app.pipelines.founder_customers.steps.plan.place_categories import categories_named
from app.pipelines.founder_customers.steps.plan.rules import check_plan

POLICY = CustomerSearchPolicy()
SF = CityCentre("San Francisco", "US", 37.788, -122.408, 873_965)


def customer_type(type_id: str, kind: str) -> dict:
    return {
        "id": type_id,
        "kind": kind,
        "name": type_id,
        "description": "Who we sell to.",
        "signals": ["a signal"],
    }


def brief(*types: dict, exclude: dict | None = None, where: dict | None = None):
    return CustomerSearchBrief.model_validate(
        {
            "product": {
                "name": "TableTap",
                "one_liner": "A till for restaurants.",
                "description": "A till.",
                "category": "Restaurant point of sale",
                "kind": "software",
            },
            "customer_types": list(types),
            "where": where or {"scope": "cities", "countries": ["US"], "cities": ["San Francisco"]},
            "exclude": exclude or {},
        }
    )


def place(place_id: str, name: str, **values) -> OverturePlace:
    defaults = dict(
        category="restaurant",
        categories=("restaurant",),
        confidence=0.9,
        status="open",
        website=f"https://{place_id}.example",
        phone="+1415",
        address="1 Main St",
        locality="San Francisco",
    )
    return OverturePlace(id=place_id, name=name, **{**defaults, **values})


class FakeReader:
    def __init__(self, found=(), centre: CityCentre | None = SF, error: str | None = None) -> None:
        self.found = list(found)
        self.centre = centre
        self.error = error
        self.read: list[list[str]] = []

    async def city(self, name, countries):
        if self.error:
            raise OvertureError(self.error)
        return self.centre

    async def places(self, centre, categories):
        if self.error:
            raise OvertureError(self.error)
        self.read.append(list(categories))
        return [p for p in self.found if set(p.categories) & set(categories)]


@pytest.fixture
def sessions(db_session):
    # Two cities are read at the same time, each with a session of its own; here
    # they share one, so they take turns.
    turn = asyncio.Lock()

    @asynccontextmanager
    async def factory():
        async with turn:
            yield db_session

    return factory


def place_state(categories=("restaurant",), **brief_values) -> SearchState:
    return SearchState(
        brief=brief(customer_type("busy", "place"), **brief_values),
        plan=SearchPlan.model_validate(
            {"customer_types": [{"id": "busy", "place_categories": list(categories)}]}
        ),
    )


# --- places -------------------------------------------------------------------------------


async def test_places_in_the_city_with_a_website_come_first(sessions):
    reader = FakeReader(
        [
            place("a", "Across The Bay", locality="Oakland", confidence=1.0),
            place("b", "No Website", website=None, confidence=0.99),
            place("c", "Best Match", confidence=0.8),
        ]
    )
    state = place_state()

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert [c.name for c in state.customers] == ["Best Match", "No Website", "Across The Bay"]
    best = state.customers[0]
    assert (best.kind, best.url, best.rank) == ("place", "https://c.example/", 1)
    assert (best.address, best.phone) == ("1 Main St, San Francisco", "+1415")
    assert best.found_by == ["overture"]
    assert best.why == "Restaurant in or near San Francisco, listed in Overture Maps."


async def test_closed_places_chains_and_excluded_names_are_dropped_and_counted(sessions):
    reader = FakeReader(
        [
            place("a", "Open One"),
            place("b", "Shut", status="permanently_closed"),
            place("c", "Big Brand", brand="Big Brand"),
            *(place(f"d{i}", "Same Name") for i in range(3)),
            place("e", "Starbucks Soho"),
        ]
    )
    state = place_state(exclude={"companies": ["Starbucks"], "kinds": ["chains"]})

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert [c.name for c in state.customers] == ["Open One"]
    assert state.candidates_seen == 7
    assert dict(state.removed) == {"closed": 1, "chains": 4, "excluded": 1}


async def test_branches_with_different_names_are_a_chain_by_their_website(sessions):
    branches = [
        place(f"p{i}", f"Pizza Hut {street}", website=f"https://www.pizzahut.co.uk/{i}")
        for i, street in enumerate(("Strand", "Soho", "Oxford St"))
    ]
    shared = [
        place(f"s{i}", f"Cafe {i}", website=f"https://www.just-eat.co.uk/{i}") for i in range(3)
    ]
    state = place_state(exclude={"kinds": ["chains"]})

    await PlaceStage(FakeReader(branches + shared), sessions, POLICY).run(state)

    assert sorted(c.name for c in state.customers) == ["Cafe 0", "Cafe 1", "Cafe 2"]
    # A delivery app's page is not the cafe's own website.
    assert {c.url for c in state.customers} == {None}


async def test_a_business_listed_twice_is_shown_once(sessions):
    reader = FakeReader(
        [
            place("a", "Mozang Campus", website="http://school.example/"),
            place("b", "Mozang Campus", website=None),
            place("c", "Gulberg Campus", website="http://www.school.example/g"),
        ]
    )
    state = place_state()

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert len(state.customers) == 1


async def test_the_plans_categories_take_turns(sessions):
    reader = FakeReader(
        [
            place("a", "Diner", confidence=1.0),
            place("b", "Grill", confidence=0.9),
            place("c", "Corner Bar", category="bar", categories=("bar",), confidence=0.6),
        ]
    )
    state = place_state(categories=("restaurant", "bar"))

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert [c.name for c in state.customers] == ["Diner", "Corner Bar", "Grill"]


async def test_chains_stay_when_the_founder_did_not_exclude_them(sessions):
    state = place_state()

    await PlaceStage(FakeReader([place("a", "X", brand="X")]), sessions, POLICY).run(state)

    assert [c.name for c in state.customers] == ["X"]
    assert "chains" not in state.removed


async def test_a_city_is_read_once_and_then_served_from_the_copy(sessions, db_session):
    reader = FakeReader([place("a", "One"), place("b", "Tea", categories=("cafe",))])
    stage = PlaceStage(reader, sessions, POLICY)

    await stage.run(place_state())
    await stage.run(place_state())
    await stage.run(place_state(categories=("restaurant", "cafe")))

    assert reader.read == [["restaurant"], ["cafe"]]
    area = await db_session.scalar(select(PlaceArea))
    assert sorted(area.categories) == ["cafe", "restaurant"]


async def test_a_saved_city_is_never_looked_up_again(sessions):
    await PlaceStage(FakeReader([place("a", "One")]), sessions, POLICY).run(place_state())
    # This reader knows no city, so it would fail if it were asked for one.
    reader = FakeReader([place("b", "Tea", categories=("cafe",))], centre=None)
    state = place_state(categories=("cafe",))
    await PlaceStage(reader, sessions, POLICY).run(state)
    assert [c.name for c in state.customers] == ["Tea"]


async def test_saved_places_are_used_when_overture_cannot_be_read(sessions):
    await PlaceStage(FakeReader([place("a", "One")]), sessions, POLICY).run(place_state())
    state = place_state(categories=("restaurant", "cafe"))
    await PlaceStage(FakeReader(error="IOException"), sessions, POLICY).run(state)
    assert [c.name for c in state.customers] == ["One"]
    assert state.notes == [places.SAVED_ONLY_NOTE.format(city="San Francisco")]


async def test_an_old_copy_is_replaced(sessions, db_session):
    long_ago = datetime.now(UTC) - timedelta(days=POLICY.place_copy_days + 1)
    stage = PlaceStage(FakeReader([place("old", "Gone")]), sessions, POLICY)
    await stage.run(place_state())
    area = await db_session.scalar(select(PlaceArea))
    area.loaded_at = long_ago
    await db_session.flush()

    state = place_state()
    await PlaceStage(FakeReader([place("new", "Here")]), sessions, POLICY).run(state)

    assert [c.name for c in state.customers] == ["Here"]
    assert await db_session.scalar(select(func.count()).select_from(Place)) == 1


@pytest.mark.parametrize(
    ("reader", "where", "note"),
    [
        (None, None, places.TURNED_OFF_NOTE),
        (FakeReader(), {"scope": "worldwide"}, places.NO_CITY_NOTE),
        (
            FakeReader(centre=None),
            None,
            places.CITY_UNKNOWN_NOTE.format(city="San Francisco"),
        ),
        (FakeReader(error="IOException"), None, places.FAILED_NOTE.format(city="San Francisco")),
        (FakeReader(), None, places.NONE_FOUND_NOTE.format(city="San Francisco")),
    ],
)
async def test_places_that_cannot_be_searched_leave_a_note(sessions, reader, where, note):
    state = place_state(where=where)

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert state.customers == []
    assert state.notes == [note]


def trade_state(*, cities=(), where=None, **brief_values) -> SearchState:
    return SearchState(
        brief=brief(customer_type("diners", "company"), where=where, **brief_values),
        plan=SearchPlan.model_validate(
            {
                "cities": list(cities),
                "customer_types": [{"id": "diners", "place_categories": ["restaurant"]}],
            }
        ),
    )


async def test_a_company_of_a_trade_becomes_a_lead_with_its_website_and_phone(sessions):
    reader = FakeReader(
        [
            place("a", "Grill Ltd"),
            place("b", "No Website", website=None),
            place("c", "Shut", status="permanently_closed"),
        ]
    )
    state = trade_state()

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert state.customers == []
    (found,) = state.leads
    assert (found.name, found.domain, found.source) == ("Grill Ltd", "a.example", "overture")
    assert (found.type_id, found.phone) == ("diners", "+1415")
    assert found.address == "1 Main St, San Francisco"
    assert found.match == "Restaurant in or near San Francisco"
    # The one list step counts the lead itself.
    assert (state.candidates_seen, state.removed["closed"]) == (2, 1)


async def test_a_trade_lead_joins_the_same_company_found_on_the_web(sessions):
    state = trade_state()
    await PlaceStage(FakeReader([place("a", "Grill Ltd")]), sessions, POLICY).run(state)
    state.leads.append(Lead("web_search", "diners", "Grill", "a.example", "grills in SF", "named"))

    await OneListStage(None, None, None, POLICY).run(state)

    (grill,) = state.customers
    assert (grill.kind, grill.found_by) == ("company", ["overture", "web_search"])
    assert (grill.why, grill.phone) == ("Restaurant in or near San Francisco.", "+1415")
    assert state.usage["searches"]["places"]["listed"] == 1


async def test_with_no_city_named_the_plans_cities_are_searched_and_said(sessions):
    where = {"scope": "countries", "countries": ["US"]}
    state = trade_state(cities=["San Francisco"], where=where)

    await PlaceStage(FakeReader([place("a", "Grill Ltd")]), sessions, POLICY).run(state)

    assert len(state.leads) == 1
    assert state.notes == [places.CITIES_NOTE.format(cities="San Francisco")]


async def test_two_types_take_turns_and_never_show_the_same_place(sessions):
    reader = FakeReader([place(str(i), f"Place {i}", confidence=1 - i / 10) for i in range(4)])
    state = SearchState(
        brief=brief(customer_type("busy", "place"), customer_type("new", "place")),
        plan=SearchPlan.model_validate(
            {
                "customer_types": [
                    {"id": "busy", "place_categories": ["restaurant"]},
                    {"id": "new", "place_categories": ["restaurant"]},
                ]
            }
        ),
    )

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert [(c.name, c.customer_type) for c in state.customers] == [
        ("Place 0", "busy"),
        ("Place 1", "new"),
        ("Place 2", "busy"),
        ("Place 3", "new"),
    ]


async def test_a_large_city_is_stored_in_batches(db_session, monkeypatch):
    monkeypatch.setattr(places_db, "INSERT_BATCH", 2)

    await places_db.store_places(
        db_session,
        centre=SF,
        categories=["restaurant"],
        places=[place(str(i), f"P{i}") for i in range(5)],
        fresh_after=datetime.now(UTC) - timedelta(days=1),
    )

    assert await db_session.scalar(select(func.count()).select_from(Place)) == 5


def test_a_bigger_city_is_searched_wider():
    assert radius_km(None) < radius_km(873_965) < radius_km(8_908_083)


def test_only_a_well_formed_release_is_put_in_the_path():
    assert latest_release(json.dumps({"latest": "2026-11-18.0"}).encode()) == "2026-11-18.0"
    for bad in (b"not json", b"{}", json.dumps({"latest": "../x"}).encode()):
        with pytest.raises(OvertureError):
            latest_release(bad)


def test_only_the_place_files_that_cover_a_city_are_read():
    west, east = PlaceFile("w", (-180, -90, 0, 90)), PlaceFile("e", (0, -90, 180, 90))

    assert files_over([west, east], 74.2, 31.4, 74.5, 31.7) == ["e"]
    assert files_over([west, east], -0.3, 51.3, 0.1, 51.7) == ["w", "e"]


def test_a_place_file_is_trusted_only_with_a_known_kind_of_name():
    def item(name: str) -> bytes:
        href = f"https://bucket.example/release/{name}"
        return json.dumps({"bbox": [0, 1, 2, 3], "assets": {"aws": {"href": href}}}).encode()

    name = "part-00003-38f6937b-ac4b-c000.zstd.parquet"
    assert place_file(item(name)) == PlaceFile(name, (0, 1, 2, 3))
    for bad in (b"not json", b"{}", b"[]", item("x'); DROP.parquet"), item("*")):
        with pytest.raises(OvertureError):
            place_file(bad)


def test_file_pages_must_be_the_catalogues_own():
    def page(href: str) -> bytes:
        return json.dumps({"links": [{"rel": "root", "href": "x"}, {"rel": "item", "href": href}]})

    ours = "https://stac.overturemaps.org/2026-12-16.0/places/place/00000/00000.json"
    assert file_links(page(ours), "2026-12-16.0") == [ours]
    for bad in (page("https://evil.example/a.json"), json.dumps({"links": []}), "{}"):
        with pytest.raises(OvertureError):
            file_links(bad, "2026-12-16.0")


async def test_every_search_in_the_worker_takes_turns_reading_the_map(monkeypatch):
    monkeypatch.setattr(overture, "_one_read", asyncio.Semaphore(1))
    guard, now, most = threading.Lock(), 0, 0

    class Connection:
        def execute(self, sql, params):
            nonlocal now, most
            with guard:
                now += 1
                most = max(most, now)
            time.sleep(0.02)
            with guard:
                now -= 1
            return self

        def fetchall(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr(overture, "_connect", Connection)
    readers = [OvertureReader(None, None) for _ in range(3)]

    await asyncio.gather(*(reader._query("SELECT 1", []) for reader in readers))

    assert most == 1


def test_the_map_is_on_unless_the_server_turns_it_off():
    assert Settings.model_fields["customer_search_places_enabled"].default is True


async def test_two_cities_are_read_and_one_that_fails_costs_only_itself(sessions):
    class OneCity(FakeReader):
        async def city(self, name, countries):
            if name == "Oakland":
                raise OvertureError("IOException")
            return SF

    where = {"scope": "cities", "countries": ["US"], "cities": ["Oakland", "San Francisco"]}
    state = place_state(where=where)

    await PlaceStage(OneCity([place("a", "Diner")]), sessions, POLICY).run(state)

    assert [c.name for c in state.customers] == ["Diner"]
    assert state.notes == [places.FAILED_NOTE.format(city="Oakland")]


# --- places from the web, when the map gives none -------------------------------------------

LISTING = SearchHit(
    "https://guide.example/best-clinics", "Best clinics", "Bay Clinic and Hill Clinic are open."
)
OWN = SearchHit("https://www.bayclinic.example/", "Bay Clinic", "Family doctors.")


def on_the_web(picks=(), hits=(LISTING, OWN), error=None):
    search, fake = search_of(*hits)
    model = FakeModel(key="companies", picks=picks, error=error)
    return WebPlaces(search, model, POLICY), fake, model


async def test_with_the_map_off_places_are_picked_from_the_web(sessions):
    named = [
        {"name": "Bay Clinic", "type": "busy", "result": 2, "own_site": True},
        {"name": "Hill Clinic", "type": "busy", "result": 1},
        {"name": "Hill Clinic", "type": "busy", "result": 1},
        {"name": "Made Up Clinic", "type": "busy", "result": 1},
    ]
    web, fake, model = on_the_web(named)
    state = place_state()

    await PlaceStage(None, sessions, POLICY, web).run(state)

    assert fake.queries == ["busy in San Francisco"]
    assert "WHERE: San Francisco" in model.source_data
    assert [(c.name, c.kind, c.url) for c in state.customers] == [
        ("Bay Clinic", "place", "https://bayclinic.example"),
        ("Hill Clinic", "place", None),
    ]
    assert state.customers[1].proof[0].url == LISTING.url
    assert state.notes == [
        places.TURNED_OFF_NOTE,
        web_places.FOUND_NOTE.format(cities="San Francisco"),
    ]


async def test_the_web_is_not_searched_when_the_map_has_places(sessions):
    web, fake, _ = on_the_web()
    state = place_state()

    await PlaceStage(FakeReader([place("a", "Diner")]), sessions, POLICY, web).run(state)

    assert fake.queries == [] and [c.name for c in state.customers] == ["Diner"]


async def test_a_type_the_map_has_no_category_for_is_looked_for_on_the_web(sessions):
    web, fake, _ = on_the_web([{"name": "Bay Clinic", "type": "busy", "result": 1}])
    state = place_state(categories=())

    await PlaceStage(FakeReader(), sessions, POLICY, web).run(state)

    assert len(fake.queries) == 1 and [c.name for c in state.customers] == ["Bay Clinic"]


async def test_an_empty_web_search_and_a_model_that_is_down_are_said(sessions):
    empty, _, _ = on_the_web(hits=())
    state = place_state()
    await PlaceStage(None, sessions, POLICY, empty).run(state)
    assert state.notes[-1] == web_places.NONE_FOUND_NOTE.format(cities="San Francisco")

    down, _, _ = on_the_web(error=LLMRateLimitError("busy"))
    state = place_state()
    policy = replace(POLICY, rate_limit_wait_seconds=0)
    down._policy = policy
    await PlaceStage(None, sessions, policy, down).run(state)
    assert state.notes[-1] == web_places.MODEL_FAILED_NOTE and state.customers == []


async def test_a_place_the_founder_left_out_is_not_picked_from_the_web(sessions):
    web, _, _ = on_the_web([{"name": "Bay Clinic", "type": "busy", "result": 1}])
    state = place_state(exclude={"companies": ["Bay Clinic"], "kinds": []})

    await PlaceStage(None, sessions, POLICY, web).run(state)

    assert state.customers == [] and sum(state.removed.values()) == 1


async def test_without_a_city_nothing_is_searched_and_it_says_so(sessions):
    web, fake, _ = on_the_web()
    where = {"scope": "countries", "countries": ["US"], "cities": []}
    state = place_state(categories=(), where=where)

    await PlaceStage(FakeReader(), sessions, POLICY, web).run(state)

    assert fake.queries == [] and state.notes == [places.NO_CITY_NOTE]


@pytest.mark.parametrize(
    ("name", "first"),
    [
        ("Local clinics", "primary_care_or_general_clinic"),
        ("Dental clinics in Leeds", "dental_clinic"),
        ("Medical centres", "primary_care_or_general_clinic"),
        ("Vets", "veterinarian"),
        ("Hair salons", "hair_salon"),
        ("Training centers", None),
    ],
)
def test_a_plain_word_names_its_own_map_category(name, first):
    assert next(iter(categories_named(name)), None) == first


def test_every_category_a_word_names_is_a_real_one():
    named = {c for _, categories in place_categories._BY_WORD for c in categories}
    assert named <= place_categories.PLACE_CATEGORIES


# --- groups and people --------------------------------------------------------------------

MEETUP = SearchHit(
    "https://www.meetup.com/docker-sf/", "Docker SF | Meetup", "Monthly Docker meetup."
)
REDDIT = SearchHit("https://www.reddit.com/r/docker", "r/docker", "Docker on Reddit.")


class FakeSearch:
    def __init__(self, hits) -> None:
        self.hits = hits
        self.queries: list[str] = []

    async def search(self, query: str):
        self.queries.append(query)
        return self.hits


class FakeModel:
    def __init__(self, picks=(), error: Exception | None = None, key: str = "groups") -> None:
        self.key = key
        self.picks = list(picks)
        self.error = error
        self.source_data = ""

    async def generate_structured(self, *, system_prompt, source_data, schema):
        self.source_data = source_data
        if self.error:
            raise self.error
        return LLMStructuredResult(
            value=schema.model_validate({self.key: self.picks}),
            provider="f",
            model="f",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
        )


def group_state() -> SearchState:
    return SearchState(
        brief=brief(customer_type("groups", "community"), customer_type("makers", "person")),
        plan=SearchPlan.model_validate(
            {
                "customer_types": [
                    {"id": "groups", "web_queries": ["docker meetups", "docker forums", "c"]},
                    {"id": "makers", "web_queries": ["docker youtube", "docker blog", "d"]},
                ]
            }
        ),
    )


def search_of(*hits) -> tuple[WebSearch, FakeSearch]:
    fake = FakeSearch(list(hits))
    return WebSearch(fake, OlostepCallBudget(10)), fake


PICK = {"name": "Docker SF", "type": "groups", "result": 1, "own_page": True} | {
    "quote": "Monthly Docker meetup."
}


async def test_a_group_keeps_the_results_link_and_a_real_quote():
    search, fake = search_of(MEETUP)
    state = group_state()

    await GroupStage(search, FakeModel([PICK]), POLICY).run(state)

    [group] = state.customers
    assert (group.kind, group.name, group.url) == ("community", "Docker SF", MEETUP.url)
    assert group.proof[0].quote == "Monthly Docker meetup."
    assert fake.queries == ["docker meetups", "docker youtube", "docker forums", "docker blog"]


async def test_platforms_we_may_not_use_never_reach_the_model():
    search, _ = search_of(REDDIT, MEETUP)
    model = FakeModel([PICK | {"result": 2}])

    await GroupStage(search, model, POLICY).run(group_state())

    assert "reddit" not in model.source_data.lower()
    assert MEETUP.url in model.source_data


async def test_a_failed_model_or_no_results_leaves_a_note():
    failed, empty, unset = group_state(), group_state(), group_state()

    await GroupStage(
        search_of(MEETUP)[0], FakeModel(error=LLMRateLimitError("slow down")), POLICY
    ).run(failed)
    await GroupStage(search_of()[0], FakeModel(), POLICY).run(empty)
    await GroupStage(None, FakeModel(), POLICY).run(unset)

    assert failed.notes == [groups.MODEL_FAILED_NOTE]
    assert empty.notes == [groups.NONE_FOUND_NOTE]
    assert unset.notes == [groups.NO_WEB_SEARCH_NOTE]


async def test_no_search_is_paid_for_when_no_model_can_read_it():
    search, fake = search_of(MEETUP)

    await GroupStage(search, None, POLICY).run(group_state())

    assert fake.queries == []


def test_invented_names_and_repeats_are_dropped_and_an_invented_quote_replaced():
    item = ResultItem(1, "groups", "q", "meetup.com", MEETUP.url, MEETUP.title, MEETUP.description)

    found = groups_from_picks(
        [
            GroupPick(name="Kubernetes Club", type="groups", result=1),
            GroupPick(name="Docker SF", type="unknown", result=1),
            GroupPick(name="Docker SF", type="groups", result=9),
            GroupPick(name="Docker SF", type="groups", result=1, quote="10,000 members"),
            GroupPick(name="docker sf", type="groups", result=1),
        ],
        results=[item],
        kinds={"groups": "community"},
        max_quote_chars=300,
        limit=20,
    )

    assert [(g.name, g.proof[0].quote) for g in found] == [("Docker SF", "Monthly Docker meetup.")]
    assert allowed_results([item]) == [item]


@pytest.mark.parametrize(
    ("own_page", "title", "url"),
    [
        (True, "Docker SF", "https://docker-sf.example/"),
        (False, "Docker SF", None),
        (True, "12 best Docker groups: Docker SF", None),
    ],
)
def test_a_link_is_only_given_for_the_groups_own_page(own_page, title, url):
    item = ResultItem(
        1, "groups", "q", "docker-sf.example", "https://docker-sf.example/", title, "Docker SF."
    )

    [group] = groups_from_picks(
        [GroupPick(name="Docker SF", type="groups", result=1, own_page=own_page)],
        results=[item],
        kinds={"groups": "community"},
        max_quote_chars=300,
        limit=20,
    )

    assert group.url == url
    assert group.proof[0].url == "https://docker-sf.example/"


def test_an_app_store_page_is_not_the_groups_own_page():
    url = "https://play.google.com/store/apps/details?id=org.pce"
    item = ResultItem(1, "groups", "q", "google.com", url, "Schools Chamber", "For principals.")

    [group] = groups_from_picks(
        [GroupPick(name="Schools Chamber", type="groups", result=1, own_page=True)],
        results=[item],
        kinds={"groups": "community"},
        max_quote_chars=300,
        limit=20,
    )

    assert (group.url, group.proof[0].url) == (None, url)


def test_two_pages_of_one_website_are_one_group():
    items = [
        ResultItem(i, "groups", "q", "club.example", f"https://club.example/{i}", title, "")
        for i, title in enumerate(("The Club", "About the club"), start=1)
    ]

    found = groups_from_picks(
        [
            GroupPick(name="The Club", type="groups", result=1, own_page=True),
            GroupPick(name="About the club", type="groups", result=2, own_page=True),
        ],
        results=items,
        kinds={"groups": "community"},
        max_quote_chars=300,
        limit=20,
    )

    assert [g.name for g in found] == ["The Club"]


def test_a_subreddit_named_by_another_page_is_dropped():
    item = ResultItem(1, "groups", "q", "blog.example", "https://blog.example/", "Groups", "r/sre")

    assert not groups_from_picks(
        [GroupPick(name="r/sre", type="groups", result=1)],
        results=[item],
        kinds={"groups": "community"},
        max_quote_chars=300,
        limit=20,
    )


# --- every kind together ------------------------------------------------------------------


def found(kind: str, rank: int) -> FoundCustomer:
    return FoundCustomer(
        kind=kind, name=f"{kind}{rank}", customer_type="t", why="", rank=rank, proof=[]
    )


def test_the_kinds_take_turns_in_the_final_order():
    ordered = in_turns(
        [found("community", 1), found("company", 2), found("company", 1), found("place", 1)]
    )

    assert [(c.name, c.rank) for c in ordered] == [
        ("company1", 1),
        ("place1", 2),
        ("community1", 3),
        ("company2", 4),
    ]


async def test_one_kind_crashing_keeps_the_others():
    class Good:
        name = "companies"

        async def run(self, state):
            state.customers.append(found("company", 1))

    class Bad:
        name = "places"

        async def run(self, state):
            raise RuntimeError("boom")

    state = group_state()
    await GatherStage([Bad(), Good()]).run(state)

    assert [c.name for c in state.customers] == ["company1"]
    assert state.notes == [gather.FAILED_NOTE.format(name="places")]
    assert {t["stage"] for t in state.timings} == {"companies", "places"}


# --- the plan's web searches for companies ------------------------------------------------


def planned_queries(*queries: str) -> list[str]:
    plan = check_plan(
        SearchPlan.model_validate({"customer_types": [{"id": "co", "web_queries": list(queries)}]}),
        brief(customer_type("co", "company")),
        POLICY,
    )
    return plan.customer_types[0].web_queries


def test_hiring_searches_are_dropped_because_discovery_covers_them():
    assert planned_queries("startups hiring first DevOps engineer", "companies on Kubernetes") == [
        "companies on Kubernetes"
    ]
    assert planned_queries("startups hiring engineers") == ["startups hiring engineers"]


# --- fix 7: a search the plan turned off makes no call ------------------------------------


def turned_off(state: SearchState, name: str) -> SearchState:
    from app.pipelines.founder_customers.core import searches
    from app.pipelines.founder_customers.schemas.plan import SearchChoice

    state.plan.searches = [SearchChoice(name=n, use=n != name) for n in searches.SEARCH_NAMES]
    return state


async def test_places_the_plan_turned_off_make_no_read(sessions):
    from app.pipelines.founder_customers.core import searches

    reader = FakeReader([place("a", "Open One")])
    state = turned_off(place_state(), searches.PLACES)

    await PlaceStage(reader, sessions, POLICY).run(state)

    assert reader.read == [] and state.customers == [] and state.notes == []


async def test_communities_the_plan_turned_off_make_no_search_and_no_model_call():
    from app.pipelines.founder_customers.core import searches

    search, fake = search_of(MEETUP)
    model = FakeModel([PICK])

    state = turned_off(group_state(), searches.COMMUNITIES)
    await GroupStage(search, model, POLICY).run(state)

    assert fake.queries == [] and state.customers == [] and model.source_data == ""
