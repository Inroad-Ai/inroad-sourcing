"""Step 6: the people of each customer, and the one model call that chooses
who to write to. Names and emails never leave the people tables."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

from app.core.errors import AppError
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.runner import result_to_dict
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import ContactRoute
from app.pipelines.founder_customers.schemas.verdicts import Verdict
from app.pipelines.founder_customers.steps.contacts.stage import ContactStage
from app.pipelines.founder_customers.steps.research import people as people_module
from app.pipelines.founder_customers.steps.research.people import (
    PEOPLE_OFF_NOTE,
    CompanyStaff,
    PeopleCollector,
    Staff,
    staff_here,
    staff_of,
)
from app.pipelines.founder_customers.steps.research.rules import ordered_staff
from app.pipelines.founder_customers.steps.research.stage import ResearchStage
from tests.founder_customers.test_research import (
    DOCKER,
    FakeModel,
    FakeSites,
    brief,
    customer,
    page,
)

POLICY = CustomerSearchPolicy()
NAME, EMAIL = "Jane Roe", "jane.roe@acme.example"
CTO, HEAD, CEO = uuid4(), uuid4(), uuid4()


def staff(person_id: UUID, title: str, email: bool = False, seniority: str = "") -> Staff:
    return Staff(person_id, title, email, seniority)


class FakeReader:
    """What PeopleCollector gives the stage, without a database."""

    def __init__(self, found: dict[int, CompanyStaff], available: bool = True) -> None:
        self.found, self.available, self.asked = found, available, []

    async def read_all(self, domains, *, seconds, on_read=None):
        self.asked.append(dict(domains))
        found = {n: s for n, s in self.found.items() if n in domains}
        if on_read is not None:
            for number in domains:
                on_read(number, found.get(number))
        return found

    def usage(self):
        return {}


async def run(customers, model, reader, sites=None) -> SearchState:
    state = SearchState(brief=brief(), customers=list(customers))
    await ResearchStage(sites or FakeSites({}), model, POLICY, reader).run(state)
    return state


TEAM = CompanyStaff(
    (
        staff(CEO, "CEO", True, "c_level"),
        staff(HEAD, "Head of Data", False, "head_or_director"),
        staff(CTO, "CTO", True, "c_level"),
    ),
    shared_inbox=False,
)


# --- who the model is shown ---------------------------------------------------------------


def test_titles_that_share_words_with_the_buyer_titles_come_first_then_the_senior_ones():
    shown = ordered_staff(TEAM.staff, ["Head of Platform", "Head of Data"], limit=8)
    assert [s.title for s in shown] == ["Head of Data", "CTO", "CEO"]
    assert len(ordered_staff(TEAM.staff, [], limit=2)) == 2


def test_only_staff_are_kept_and_no_name_or_email_is_copied():
    def person(kind: str, title: str):
        return SimpleNamespace(
            id=uuid4(),
            display_name=NAME,
            affiliations=[
                SimpleNamespace(
                    kind=kind, roles=[SimpleNamespace(title=title, seniority="manager")]
                )
            ],
            channels=[SimpleNamespace(kind="email", value=EMAIL)],
        )

    response = SimpleNamespace(
        people=[person("staff", "CTO"), person("board", "Chair"), person("advisor", "Advisor")],
        company_channels=[SimpleNamespace(kind="email", value="hello@acme.example")],
    )

    company = staff_of(response)

    assert [s.title for s in company.staff] == ["CTO"]
    assert company.staff[0].has_email and company.shared_inbox
    assert NAME not in repr(company) and EMAIL not in repr(company)


# --- the stage ---------------------------------------------------------------------------


async def test_the_model_sees_titles_and_picks_a_person_from_the_customers_own_line():
    model = FakeModel([Verdict(number=1, keep=True, person=3)])
    reader = FakeReader({1: TEAM})

    state = await run([customer("Acme")], model, reader, FakeSites({}))

    shown = ordered_staff(TEAM.staff, ["Head of Platform"], limit=8)
    line = "; ".join(
        f"{i} {p.title}" + (" (has email)" if p.has_email else "") for i, p in enumerate(shown, 1)
    )
    assert f"PEOPLE: {line}" in model.asked[0]
    assert "buyers: Head of Platform" in model.asked[0]
    [kept] = state.customers
    assert kept.contact.buyer_id == shown[2].person_id
    assert kept.contact.people_found is True


async def test_a_number_that_is_not_on_the_line_is_ignored():
    for number in (4, -1, 99):
        state = await run(
            [customer("Acme")],
            FakeModel([Verdict(number=1, keep=True, person=number)]),
            FakeReader({1: TEAM}),
        )
        assert state.customers[0].contact.buyer_id is None
        assert state.customers[0].contact.people_found is True


async def test_zero_means_nobody_fits():
    state = await run(
        [customer("Acme")],
        FakeModel([Verdict(number=1, keep=True, person=0)]),
        FakeReader({1: TEAM}),
    )
    assert state.customers[0].contact.buyer_id is None


async def test_a_customer_without_people_has_no_people_line():
    model = FakeModel([Verdict(number=1, keep=True, person=1)])

    state = await run([customer("Acme")], model, FakeReader({}))

    assert "PEOPLE:" not in model.asked[0]
    assert state.customers[0].contact.buyer_id is None
    assert state.customers[0].contact.people_found is False


async def test_the_model_input_and_the_saved_result_hold_no_name_and_no_email():
    named = CompanyStaff((staff(CTO, "CTO", True, "c_level"),), shared_inbox=True)
    model = FakeModel([Verdict(number=1, keep=True, person=1, quote=DOCKER, why="It trains.")])
    sites = FakeSites({"https://acme.example": page(DOCKER)})

    state = await run([customer("Acme")], model, FakeReader({1: named}), sites)
    saved = json.dumps(result_to_dict(state))

    for text in (model.asked[0], saved):
        assert NAME not in text and EMAIL not in text and "acme.example/" not in EMAIL
    assert str(CTO) in saved  # the id is kept, so the api can read the name itself


async def test_only_companies_and_places_with_a_website_are_looked_up():
    model = FakeModel(
        [Verdict(number=n, keep=True) for n in range(1, 5)],
    )
    reader = FakeReader({})
    customers = [
        customer("Acme", 1),
        customer("Sites", 2, kind="place"),
        customer("Group", 3, kind="community"),
        customer("NoSite", 4, url=None),
    ]

    await run(customers, model, reader)

    assert list(reader.asked[0]) == [1, 2]


async def test_with_people_turned_off_the_search_goes_on_and_says_so():
    model = FakeModel([Verdict(number=1, keep=True)])
    reader = FakeReader({1: TEAM}, available=False)

    state = await run([customer("Acme")], model, reader)

    assert reader.asked == []
    assert PEOPLE_OFF_NOTE in state.notes and len(state.customers) == 1


async def test_the_contact_step_keeps_what_the_people_step_found():
    state = SearchState(brief=brief())
    state.customers = [
        customer("Acme", contact=ContactRoute(buyer_id=CTO, people_found=True)),
    ]

    await ContactStage().run(state)

    assert state.customers[0].contact.buyer_id == CTO
    assert state.customers[0].contact.people_found is True


# --- the collector -----------------------------------------------------------------------


@asynccontextmanager
async def _session():
    yield None


class FakeService:
    def __init__(self) -> None:
        self.ran: list[UUID] = []

    async def run(self, run_id):
        self.ran.append(run_id)


def collector(monkeypatch, *, answers, refused=(), slow=(), seconds=1.0):
    service = FakeService()

    async def create(db, *, request_id, domain):
        if domain in refused:
            raise AppError("domain_suppressed", "opted out", status_code=409)
        return SimpleNamespace(id=uuid4())

    async def read(db, *, domain, limit, cursor):
        if domain in slow:
            await asyncio.sleep(5)
        return answers[domain]

    monkeypatch.setattr(people_module, "create_inline_run", create)
    monkeypatch.setattr(people_module, "read_company_people", read)
    return PeopleCollector(_session, POLICY, "search-1", lambda: service), service


def response(title: str):
    person = SimpleNamespace(
        id=uuid4(),
        affiliations=[
            SimpleNamespace(kind="staff", roles=[SimpleNamespace(title=title, seniority="")])
        ],
        channels=[],
    )
    return SimpleNamespace(people=[person], company_channels=[])


async def test_an_opted_out_company_is_skipped(monkeypatch):
    reader, service = collector(
        monkeypatch,
        answers={"ok.example": response("CTO")},
        refused={"out.example"},
    )

    found = await reader.read_all({1: "out.example", 2: "ok.example"}, seconds=1)

    assert list(found) == [2] and len(service.ran) == 1
    assert reader.usage()["people_skipped"] == 1


async def test_a_slow_company_costs_only_itself(monkeypatch):
    reader, _ = collector(
        monkeypatch,
        answers={"fast.example": response("CTO"), "slow.example": response("CEO")},
        slow={"slow.example"},
    )

    found = await reader.read_all({1: "slow.example", 2: "fast.example"}, seconds=0.2)

    assert list(found) == [2]


async def test_every_company_is_reported_as_soon_as_it_is_done(monkeypatch):
    reader, _ = collector(
        monkeypatch,
        answers={"fast.example": response("CTO"), "slow.example": response("CEO")},
        slow={"slow.example"},
    )
    told: dict[int, bool] = {}

    def on_read(number, company):
        told[number] = company is not None

    await reader.read_all(
        {1: "slow.example", 2: "fast.example", 3: "github.com"}, seconds=0.2, on_read=on_read
    )

    # A shared site is left out, and one given up on is still reported.
    assert told == {1: False, 2: True, 3: False}
    assert list(told)[0] == 3


async def test_shared_sites_are_not_looked_up(monkeypatch):
    reader, service = collector(monkeypatch, answers={})

    found = await reader.read_all({1: "github.com", 2: "facebook.com"}, seconds=1)

    assert found == {} and service.ran == []


async def test_each_company_gets_its_own_run_keyed_by_the_search(monkeypatch):
    seen: list[str] = []

    async def create(db, *, request_id, domain):
        seen.append(request_id)
        return SimpleNamespace(id=uuid4())

    reader, _ = collector(monkeypatch, answers={"ok.example": response("CTO")})
    monkeypatch.setattr(people_module, "create_inline_run", create)

    await reader.read_all({1: "ok.example"}, seconds=1)

    assert seen == ["customer-search/search-1/ok.example"]


# --- fix 3: the right eight titles ------------------------------------------------------


def team(*titles: tuple[str, str]) -> list[Staff]:
    return [staff(uuid4(), title, False, seniority) for title, seniority in titles]


def test_the_chief_technology_officer_comes_first_for_a_cto():
    people = team(
        ("Founder of a sub-brand", "founder"),
        ("COO", "c_level"),
        ("CRO", "c_level"),
        ("Chief Client Officer", "c_level"),
        ("Chief Executive Officer", "c_level"),
        ("Chief Financial Officer", "c_level"),
        ("Chief Growth Officer", "c_level"),
        ("Chief Marketing Officer", "c_level"),
        ("Chief Operating Officer", "c_level"),
        ("Chief Strategy Officer", "c_level"),
        ("Chief Technology Officer", "c_level"),
    )

    shown = ordered_staff(people, ["Engineering Teams", "CTO"], limit=8)

    assert shown[0].title == "Chief Technology Officer"
    assert len(shown) == 8
    # Then the leaders of the company, before other chiefs.
    assert {s.title for s in shown[1:3]} == {"Founder of a sub-brand", "Chief Executive Officer"}


def test_the_short_title_matches_the_long_one_on_both_sides():
    for wanted, title in (("CTO", "Chief Technology Officer"), ("Chief Technology Officer", "CTO")):
        people = team(("Chief Client Officer", "c_level"), (title, "c_level"))
        assert ordered_staff(people, [wanted], limit=1)[0].title == title


def test_rank_words_alone_do_not_make_a_match():
    people = team(("Chief Client Officer", "c_level"), ("Head of Data", "head_or_director"))
    # Neither is a CTO, and a rank word is not a shared word: seniority orders them.
    assert ordered_staff(people, ["CTO"], limit=2)[0].title == "Chief Client Officer"


def test_somebody_with_another_employer_in_the_title_is_not_staff():
    here, quoted = Staff(uuid4(), "Head of Platform", False), Staff(uuid4(), "CTO, Globex", True)
    company = CompanyStaff((quoted, here), False)
    assert staff_here(company, ["Acme", "acme"]) == (here,)
    assert staff_here(None, ["Acme"]) == ()


def test_a_sentence_from_a_page_is_not_a_job_title():
    def person(title: str):
        return SimpleNamespace(
            id=uuid4(),
            affiliations=[
                SimpleNamespace(kind="staff", roles=[SimpleNamespace(title=title, seniority="")])
            ],
            channels=[],
        )

    response = SimpleNamespace(
        people=[
            person("Our success is measured by:"),
            person("one two three four five six seven eight nine"),
            person("Chief Technology Officer"),
        ],
        company_channels=[],
    )

    assert [s.title for s in staff_of(response).staff] == ["Chief Technology Officer"]
