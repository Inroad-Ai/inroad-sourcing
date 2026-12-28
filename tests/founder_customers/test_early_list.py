"""Before research has decided anything, a running search already shows the
companies its searches found: marked `checking`, built only from what the
source gave, with the cheap removals applied. Research then moves the decided
ones first and drops the rejected ones."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from app.pipelines.founder_customers.core import early, live
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline, result_to_dict
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.db import places as places_db
from app.pipelines.founder_customers.db.places import PlaceRow
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCompetitor,
    FoundCustomer,
)
from app.pipelines.founder_customers.schemas.plan import SearchChoice, SearchPlan, TypePlan
from app.pipelines.founder_customers.steps.companies.leads import TECH, Lead, LeadProof
from app.pipelines.founder_customers.steps.companies.sources.own_data import OwnDataLeads
from app.pipelines.founder_customers.steps.companies.stage import CandidateStage
from app.pipelines.founder_customers.steps.gather.stage import GatherStage
from app.pipelines.founder_customers.steps.one_list.stage import OneListStage
from app.pipelines.founder_customers.steps.places.stage import PlaceStage
from app.pipelines.founder_customers.steps.research.stage import ResearchStage
from tests.founder_customers.test_live_results import Judge, Shown, _Redis, many
from tests.founder_customers.test_research import TYPE, customer
from tests.founder_customers.test_search import BRIEF, sessions  # noqa: F401
from tests.test_research_ownership import pool  # noqa: F401

POLICY = CustomerSearchPolicy()
PLAN = SearchPlan(customer_types=[TypePlan(id=TYPE)])


def brief(**changes: Any) -> CustomerSearchBrief:
    product = {**BRIEF["product"], "website": "https://labsprint.example"}
    return CustomerSearchBrief.model_validate({**BRIEF, "product": product, **changes})


def lead(name: str | None, domain: str | None = None, *, source: str = "github") -> Lead:
    domain = domain or (f"{name.lower()}.example" if name else None)
    proof = LeadProof(quote=f"{name} runs Docker everywhere", url=f"https://src.example/{name}")
    return Lead(source, TYPE, name, domain, "docker", TECH, proof)


def searching(shown: Shown, **changes: Any) -> SearchState:
    state = SearchState(brief=brief(**changes), plan=PLAN, preview=shown)
    state.early.size = POLICY.early_list_size
    return state


def names(customers: list[FoundCustomer]) -> list[str]:
    return [c.name for c in customers]


class Source:
    failed = False
    name = "fake"

    def __init__(self, *leads: Lead, after: asyncio.Event | None = None) -> None:
        self.leads = list(leads)
        self.after = after

    async def find(self, context):
        if self.after is not None:
            await self.after.wait()
        return self.leads


# --- as the sources answer --------------------------------------------------------------


async def test_the_first_source_to_answer_is_shown_while_the_others_still_search():
    release = asyncio.Event()

    class SeesFirst(Shown):
        async def __call__(self, customers):
            await super().__call__(customers)
            release.set()

    shown = SeesFirst()
    state = searching(shown)
    slow = Source(lead("Globex"), after=release)
    stage = CandidateStage([slow, Source(lead("Acme"))], POLICY)

    await asyncio.wait_for(GatherStage([stage]).run(state), timeout=5)

    assert names(shown.lists[0]) == ["Acme"]
    [acme] = shown.lists[0]
    assert acme.checking and acme.url == "https://acme.example" and acme.rank == 1
    assert [p.quote for p in acme.proof] == ["Acme runs Docker everywhere"]
    assert acme.found_by == ["github"]
    # Listed source order, whichever answered first.
    assert names(shown.lists[-1]) == ["Globex", "Acme"]


async def test_the_cheap_removals_happen_before_a_company_is_shown():
    shown = Shown()
    state = searching(
        shown,
        exclude={"companies": ["Udemy"], "kinds": []},
        already_found={"websites": ["known.example"], "names": ["Old Friend"]},
    )
    state.competitors = [
        FoundCompetitor(name="KodeKloud", website="https://kodekloud.com/", about="labs")
    ]
    story = LeadProof(quote="Story of Storyco", url="https://labsprint.example/customers")

    await early.add_leads(
        state,
        0,
        [
            lead("LabSprint"),
            lead("KodeKloud", "kodekloud.com"),
            lead("Udemy"),
            lead("Known", "known.example"),
            lead("Old Friend", "oldfriend.example"),
            Lead("web_search", TYPE, "Storyco", "storyco.example", "docker", TECH, story),
            lead("Acme"),
        ],
    )

    assert names(shown.lists[-1]) == ["Acme"]


async def test_a_competitor_learned_later_leaves_the_list():
    shown = Shown()
    state = searching(shown)
    await early.add_leads(state, 0, [lead("KodeKloud", "kodekloud.com"), lead("Acme")])

    state.competitors = [
        FoundCompetitor(name="KodeKloud", website="https://kodekloud.com/", about="labs")
    ]
    await early.refresh(state)

    assert names(shown.lists[-1]) == ["Acme"]


async def test_one_source_takes_at_most_half_and_the_list_stops_at_its_size():
    shown = Shown()
    state = searching(shown)

    await early.add_leads(state, 2, [lead(f"Gamma{i}") for i in range(9)])
    assert names(shown.lists[-1]) == [f"Gamma{i}" for i in range(5)]

    await early.add_leads(state, 0, [lead(f"Alpha{i}") for i in range(9)])
    await early.add_leads(state, 1, [lead("Beta")])

    last = shown.lists[-1]
    assert len(last) == POLICY.early_list_size
    assert names(last) == [f"Alpha{i}" for i in range(5)] + [f"Gamma{i}" for i in range(5)]
    assert [c.rank for c in last] == list(range(1, 11))


async def test_the_same_company_from_two_sources_is_one_row():
    shown = Shown()
    state = searching(shown)
    await early.add_leads(state, 1, [lead("Acme")])
    await early.add_leads(state, 0, [lead(None, "acme.example"), lead("Globex")])

    assert names(shown.lists[-1]) == ["Globex", "Acme"]


async def test_places_and_communities_are_shown_and_filtered():
    shown = Shown()
    state = searching(shown, already_found={"websites": [], "names": ["Old Group"]})
    state.customers = [
        customer("Old Group", kind="community", url="https://meetup.com/old"),
        customer("New Group", kind="community", url="https://meetup.com/new"),
        customer("Other Group", kind="community", url="https://meetup.com/other"),
        customer("Training Centre", kind="place", url=None),
    ]
    state.leads = [lead("Tradeco", source="overture")]

    await early.gathered(state, "places")
    await early.gathered(state, "groups")

    assert names(shown.lists[-1]) == ["Tradeco", "Training Centre", "New Group", "Other Group"]
    assert all(c.checking for c in shown.lists[-1])
    assert not any(c.checking for c in state.customers)


async def test_nothing_is_shown_when_the_early_list_is_off():
    shown = Shown()
    state = SearchState(brief=brief(), plan=PLAN, preview=shown)

    await early.add_leads(state, 0, [lead("Acme")])

    assert shown.lists == []


# --- before the competitors are known ---------------------------------------------------


KODEKLOUD = FoundCompetitor(name="KodeKloud", website="https://kodekloud.com/", about="labs")


def place_row(name: str) -> PlaceRow:
    return PlaceRow(
        id=name,
        name=name,
        category="school",
        website=None,
        site=None,
        phone=None,
        address=None,
        locality=None,
    )


async def test_places_are_shown_before_the_competitors_finish_and_one_leaves(monkeypatch):
    rows = [place_row("KodeKloud Lahore"), place_row("Acme Academy")]

    @asynccontextmanager
    async def session():
        yield None

    async def count(db, **_):
        return places_db.PlaceCounts(seen=2, closed=0, chains=0)

    async def best(db, **_):
        return rows

    async def ready(self, state, city, wanted):
        return uuid4()

    monkeypatch.setattr(places_db, "count", count)
    monkeypatch.setattr(places_db, "best", best)
    monkeypatch.setattr(PlaceStage, "_ready", ready)
    shown = Shown()
    state = searching(shown, where={"scope": "cities", "countries": ["PK"], "cities": ["Lahore"]})
    state.brief = state.brief.model_copy(
        update={
            "customer_types": [state.brief.customer_types[0].model_copy(update={"kind": "place"})]
        }
    )
    state.plan = SearchPlan(
        customer_types=[TypePlan(id=TYPE, place_categories=["school"])],
        searches=[SearchChoice(name="places")],
    )
    state.competitors_known.clear()

    running = asyncio.create_task(GatherStage([PlaceStage(object(), session, POLICY)]).run(state))
    async with asyncio.timeout(5):
        while not shown.lists:
            await asyncio.sleep(0)
    assert not running.done()
    assert names(shown.lists[-1]) == ["KodeKloud Lahore", "Acme Academy"]

    state.competitors = [KODEKLOUD]
    state.competitors_known.set()
    await running

    assert names(shown.lists[-1]) == ["Acme Academy"]
    assert names(state.customers) == ["Acme Academy"]
    assert state.removed["competitors"] == 1


async def test_saved_data_shows_its_unnamed_searches_before_the_competitors_finish():
    class Saved:
        name = "saved"

        async def find(self, db, context):
            competitors = await context.competitors()
            return [lead("Acme"), lead("Initech"), *(lead(f"Uses{c.name}") for c in competitors)]

    @asynccontextmanager
    async def session():
        yield None

    shown = Shown()
    state = searching(shown)
    state.plan = SearchPlan(
        customer_types=[TypePlan(id=TYPE)], searches=[SearchChoice(name="saved_data")]
    )
    state.competitors_known.clear()
    stage = CandidateStage([OwnDataLeads(session, [Saved()])], POLICY)

    running = asyncio.create_task(GatherStage([stage]).run(state))
    async with asyncio.timeout(5):
        while not shown.lists:
            await asyncio.sleep(0)
    assert names(shown.lists[-1]) == ["Acme", "Initech"]

    # Initech turns out to be a competitor.
    state.competitors = [
        FoundCompetitor(name="Initech", website="https://initech.example/", about="labs")
    ]
    await early.refresh(state)
    assert names(shown.lists[-1]) == ["Acme"]
    state.competitors_known.set()
    await running

    assert names(shown.lists[-1]) == ["Acme", "UsesInitech"]
    # The result's leads are the same as one pass with the competitors known.
    assert [x.name for x in state.leads] == ["Acme", "Initech", "UsesInitech"]


# --- the one list -----------------------------------------------------------------------


async def test_after_the_one_list_only_shortlisted_companies_stay_and_the_list_fills_up():
    shown = Shown()
    state = searching(shown)
    await early.add_leads(state, 0, [lead("Cut"), lead("Acme")])
    state.leads = [lead("Acme"), *(lead(f"Company{i:02}") for i in range(12))]

    await OneListStage(None, None, None, POLICY).run(state)

    last = shown.lists[-1]
    assert names(last)[0] == "Acme" and "Cut" not in names(last)
    assert len(last) == POLICY.early_list_size
    assert all(c.checking for c in last)


# --- research ---------------------------------------------------------------------------


async def test_decided_customers_come_first_and_a_rejected_one_disappears():
    shown = Shown()
    state = searching(shown)
    state.customers = many(12)
    await early.shortlisted(state)

    await ResearchStage(None, Judge(remove={"Company2"}), POLICY).run(state)

    live_list = shown.lists[-1]
    assert names(live_list) == [f"Company{i}" for i in (1, 3, 4, 5, 6, 7, 8, 9, 10)]
    assert [c.checking for c in live_list] == [False] * 7 + [True] * 2
    assert [c.rank for c in live_list] == list(range(1, 10))
    stored = result_to_dict(state)["customers"]
    assert stored and not any(c["checking"] for c in stored)


async def test_early_rows_all_rejected_by_research_are_cleared():
    shown = Shown()
    state = searching(shown)
    state.customers = many(10)
    state.early.size = 8
    await early.shortlisted(state)

    await ResearchStage(None, Judge(remove={f"Company{i}" for i in range(1, 9)}), POLICY).run(state)

    assert shown.lists[-1] == []


# --- the runner and the store -----------------------------------------------------------


class Finds:
    name = "one_list"

    async def run(self, state: SearchState) -> None:
        state.customers = [customer("Acme", phone="+1 555 0100")]
        await early.shortlisted(state)


async def test_the_time_of_the_first_row_is_recorded():
    shown = Shown()

    state = await CustomerSearchPipeline([Finds()]).run(brief(), on_customers=shown)

    [[acme]] = shown.lists
    assert acme.checking and acme.contact.route == "phone"
    [timing] = [t for t in state.timings if t["stage"] == "first_live"]
    assert timing["first_live_seconds"] >= 0 and timing["ms"] >= 0


async def test_no_timing_without_a_live_list():
    state = await CustomerSearchPipeline([Finds()]).run(brief())

    assert [t["stage"] for t in state.timings] == ["one_list"]


async def test_the_policy_can_turn_the_early_list_off():
    shown = Shown()
    pipeline = CustomerSearchPipeline([Finds()], policy=CustomerSearchPolicy(early_list_size=0))

    await pipeline.run(brief(), on_customers=shown)

    assert shown.lists == []


async def test_the_live_store_keeps_the_checking_mark():
    redis = _Redis()
    await live.save(redis, "s-1", 1, [customer("Acme", checking=True)])

    [acme] = await live.load(redis, "s-1", 1)
    assert acme.checking


async def test_the_status_read_returns_early_rows_and_the_result_has_none(
    sessions,  # noqa: F811
    pool,  # noqa: F811
    monkeypatch,
):
    from app.core.settings import settings
    from app.pipelines.founder_customers.api import service as customer_search_api
    from app.pipelines.founder_customers.jobs import find_customers as job
    from tests.founder_customers.test_search import _pending
    from tests.test_research_ownership import API, as_, client

    redis = _Redis()
    search = await _pending(sessions)
    reads: list[dict[str, Any]] = []

    async def status() -> dict[str, Any]:
        async with client() as c:
            return (await c.get(f"/v1/customer-searches/{search.id}", headers=as_(API))).json()

    class FindsAndReads(Finds):
        async def run(self, state: SearchState) -> None:
            await super().run(state)
            reads.append(await status())

    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(
        job,
        "_pipeline",
        lambda redis=None, search_id="": (CustomerSearchPipeline([FindsAndReads()]), []),
    )
    monkeypatch.setattr(customer_search_api, "get_redis_pool", lambda: redis)

    await job.find_customers({"redis": redis}, str(search.id))
    final = await status()

    assert [(c["name"], c["checking"]) for c in reads[0]["customers"]] == [("Acme", True)]
    assert [(c["name"], c["checking"]) for c in final["customers"]] == [("Acme", False)]
    assert final["timings"][-1]["stage"] == "first_live"
