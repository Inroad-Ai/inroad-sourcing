"""Step 6 holds every customer to its customer type: a business of another
kind, or a known size outside the one the type states, is removed. The model
is faked."""

from __future__ import annotations

import pytest

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief
from app.pipelines.founder_customers.schemas.verdicts import Verdict, Verdicts
from app.pipelines.founder_customers.shared.model_calls import data_room
from app.pipelines.founder_customers.steps.research.prompt import CustomerFacts, system_prompt
from app.pipelines.founder_customers.steps.research.rules import decide
from app.pipelines.founder_customers.steps.research.sizes import StaffSize, staff_size
from tests.founder_customers.test_plan import BRIEF
from tests.founder_customers.test_research import (
    DOCKER,
    FakeModel,
    FakeSites,
    customer,
    page,
    run,
)

SOFTWARE = "software-houses"
AGENCIES = "dev-agencies"
CATERER_TEXT = "We cater weddings, corporate events and private parties across Lahore."
SOFTWARE_TEXT = "We build custom software for banks and run every service on Docker."


def software_brief() -> CustomerSearchBrief:
    types = [
        {
            "id": SOFTWARE,
            "kind": "company",
            "name": "Software houses with 50+ staff",
            "description": "Software development companies whose engineers need Docker skills.",
            "signals": ["Job posts asking for Docker"],
            "buyer_titles": ["CTO"],
        },
        {
            "id": AGENCIES,
            "kind": "company",
            "name": "Web agencies",
            "description": "Small agencies that build websites for clients.",
            "signals": ["Builds websites"],
            "buyer_titles": ["Founder"],
        },
        BRIEF["customer_types"][1],
    ]
    return CustomerSearchBrief.model_validate(
        {**BRIEF, "customer_types": types, "exclude": {"companies": [], "kinds": []}}
    )


def found(name: str, rank: int = 1, **values):
    return customer(name, rank, customer_type=SOFTWARE, **values)


async def test_a_caterer_found_for_software_houses_is_removed_with_a_reason():
    caterer, house = found("Royal Caterers", 1), found("Codeworks", 2)
    sites = FakeSites({caterer.url: page(CATERER_TEXT), house.url: page(SOFTWARE_TEXT)})
    model = FakeModel(
        [
            # The model still thinks the caterer could use the product.
            Verdict(number=1, type="none", keep=True, staff=40),
            Verdict(number=2, type=SOFTWARE, keep=True, staff=120, fit="strong"),
        ]
    )

    state = await run([caterer, house], model, sites, the_brief=software_brief())

    assert [c.name for c in state.customers] == ["Codeworks"]
    assert state.removed["not_a_fit"] == 1
    assert '"type"' in system_prompt(CustomerSearchPolicy())


def facts_of(*customers):
    return [CustomerFacts(n, c, (DOCKER,)) for n, c in enumerate(customers, 1)]


def decide_with(verdicts, *customers, brief=None):
    return decide(
        facts_of(*customers),
        verdicts,
        pages={1: [page(DOCKER)]},
        excluded_kinds=(),
        max_quote_chars=300,
        max_proofs=3,
        giant_staff=2_000,
        customer_types=(brief or software_brief()).customer_types,
    )


def test_a_company_with_no_staff_count_is_never_removed_for_size():
    kept, removed, _ = decide_with(
        [Verdict(number=1, type=SOFTWARE, keep=True, staff=0)], found("A")
    )
    assert len(kept) == 1 and not removed


def test_a_known_staff_count_below_the_stated_size_is_removed():
    kept, removed, _ = decide_with(
        [Verdict(number=1, type=SOFTWARE, keep=True, staff=12)], found("A")
    )
    assert kept == [] and removed == {"not_a_fit": 1}


def test_a_customer_of_another_listed_type_moves_to_that_type():
    verdict = Verdict(number=1, type=AGENCIES, keep=True, staff=12)
    [kept], removed, _ = decide_with([verdict], found("Pixel Studio"))
    assert kept.customer_type == AGENCIES and not removed


def test_a_type_of_another_kind_or_unknown_or_left_out_changes_nothing():
    for said in ("devops-communities", "made-up-type", ""):
        [kept], removed, _ = decide_with([Verdict(number=1, type=said, keep=True)], found("A"))
        assert kept.customer_type == SOFTWARE and not removed


def test_a_community_that_is_none_of_the_types_is_removed():
    group = customer("Food Lovers Lahore", kind="community", customer_type="devops-communities")
    kept, removed, _ = decide_with([Verdict(number=1, type="none", keep=True)], group)
    assert kept == [] and removed == {"not_a_fit": 1}


def test_without_customer_types_nothing_is_checked():
    kept, _, _ = decide(
        facts_of(found("A")),
        [Verdict(number=1, type="none", keep=True, staff=3)],
        pages={},
        excluded_kinds=(),
        max_quote_chars=300,
        max_proofs=3,
        giant_staff=2_000,
    )
    assert len(kept) == 1


def test_a_customer_already_using_the_product_is_removed():
    verdict = Verdict(number=1, type=SOFTWARE, keep=False, reason="already_customer")
    assert decide_with([verdict], found("A"))[1] == {"already_found": 1}


def test_a_reason_that_only_repeats_the_founders_sign_is_not_shown():
    copied = Verdict(
        number=1,
        type=SOFTWARE,
        keep=True,
        why="They have job posts asking for Docker.",
        quote=DOCKER,
    )
    [kept], _, _ = decide_with([copied], found("A"))
    assert kept.why == "Found by job posts."
    backed = copied.model_copy(update={"why": "They train each new engineer on Docker."})
    [kept], _, _ = decide_with([backed], found("A"))
    assert kept.why.startswith("They train each new engineer on Docker.")


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("Software houses with 50+ staff", StaffSize(50, None)),
        ("Firms with more than 1,000 employees", StaffSize(1000, None)),
        ("At least 20 engineers", StaffSize(20, None)),
        ("Startups with fewer than 50 people", StaffSize(None, 50)),
        ("Agencies of 10-200 staff", StaffSize(10, 200)),
        ("Teams of 5 to 30 developers", StaffSize(5, 30)),
        ("Software houses in Lahore", StaffSize()),
        ("Clinics with 3+ locations", StaffSize()),
        ("Top 50 banks", StaffSize()),
    ],
)
def test_the_size_a_type_states_is_read_from_plain_size_words(text, size):
    assert staff_size(text) == size


def test_the_decide_prompt_leaves_room_for_the_customers():
    system = system_prompt(CustomerSearchPolicy())
    room = data_room(system, Verdicts, max_input=CustomerSearchPolicy().decide_max_input)
    assert room >= 80_000
