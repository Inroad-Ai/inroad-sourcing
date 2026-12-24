"""Fix 1 and 2: a job post never claims a role it does not fit, and a general
technology never searches GitHub."""

from __future__ import annotations

from types import SimpleNamespace

from app.domain.company_discovery import Candidate, CandidateSource
from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.shared.job_titles import (
    is_general_technology,
    shares_topic,
)
from app.pipelines.founder_customers.steps.companies.leads import (
    MATCH_POINTS,
    ROLE,
    ROLE_WORD,
    merge,
    why,
)
from app.pipelines.founder_customers.steps.companies.sources.discovery import DiscoveryLeads
from app.pipelines.founder_customers.steps.companies.stage import company_types
from app.pipelines.founder_customers.steps.plan.rules import check_plan, fallback_plan
from tests.founder_customers.test_companies import context, state_with_plan
from tests.founder_customers.test_plan import BRIEF, GOOD, brief

POLICY = CustomerSearchPolicy()
ROLE_NAME = "Data Extraction Engineer"


class Runner:
    def __init__(self, titles: list[str]) -> None:
        self.titles = titles

    async def run(self, request):
        candidates = [
            Candidate(
                CandidateSource.ATS_BOARD,
                f"Company{i}",
                domain=f"company{i}.example",
                role_titles=[title],
                proof_url=f"https://boards.example/{i}",
            )
            for i, title in enumerate(self.titles)
        ]
        return SimpleNamespace(candidates=candidates)

    def usage(self):
        return {}


def with_role(role: str = ROLE_NAME):
    state = state_with_plan()
    state.plan.customer_types[0].hiring_roles = [role]
    return context(types=company_types(state))


async def leads_for(titles: list[str]):
    return await DiscoveryLeads(Runner(titles)).find(with_role())


# --- fix 1 --------------------------------------------------------------------------------


async def test_a_title_that_fits_the_role_matches_it():
    [lead] = await leads_for(["Senior Data Extraction Engineer"])
    assert (lead.match, lead.match_kind) == (ROLE_NAME, ROLE)


async def test_a_title_that_shares_a_word_matches_under_its_own_title_for_less():
    [lead] = await leads_for(["Data Engineer"])
    assert (lead.match, lead.match_kind) == ("Data Engineer", ROLE_WORD)
    assert MATCH_POINTS[ROLE_WORD] == 1 < MATCH_POINTS[ROLE]
    text = why(merge([lead], max_proofs=3)[0])
    assert ROLE_NAME not in text and "Data Engineer" in text


async def test_a_title_that_shares_nothing_or_is_general_is_dropped():
    titles = [
        "Systems Engineer - Network Data Plane Software",
        "Software Engineer",
        "Senior Product Manager",
        "Accountant",
    ]
    found = await leads_for(titles)
    assert [lead.match for lead in found] == [titles[0]] or found == []
    assert all(ROLE_NAME not in (lead.match or "") for lead in found)
    assert "Software Engineer" not in [lead.match for lead in found]


def test_rank_and_worker_words_are_not_a_shared_word():
    assert shares_topic("Data Engineer", ROLE_NAME)
    assert not shares_topic("Senior Software Engineer", ROLE_NAME)
    assert not shares_topic("Engineering Manager", "Platform Engineer")


# --- fix 2 --------------------------------------------------------------------------------


def test_general_technologies_are_known_in_every_spelling():
    for name in (
        "Python",
        "Node.js",
        "NodeJS",
        "node js",
        "C++",
        "C#",
        "TypeScript",
        "GitHub",
        "REST API",
        "LLM",
    ):
        assert is_general_technology(name), name
    for name in ("BeautifulSoup", "Playwright", "Puppeteer", "Kubernetes"):
        assert not is_general_technology(name), name


def plan_with_tech(terms: list[str], *, fallback: bool = False) -> SearchPlan:
    data = {**GOOD}
    data["customer_types"] = [{**GOOD["customer_types"][0], "tech_terms": terms}]
    only = {**BRIEF, "customer_types": BRIEF["customer_types"][:1]}
    if fallback:
        return fallback_plan(brief(**only), POLICY)
    return check_plan(SearchPlan.model_validate(data), brief(**only), POLICY)


def test_general_technologies_are_dropped_and_specific_ones_kept():
    plan = plan_with_tech(["Python", "NodeJS", "Playwright", "Docker"])
    assert plan.customer_types[0].tech_terms == ["Playwright"]


def test_github_is_off_when_no_technology_is_left():
    plan = plan_with_tech(["Python", "NodeJS"])
    github = next(c for c in plan.searches if c.name == searches.GITHUB)
    assert plan.customer_types[0].tech_terms == [] and github.use is False


def test_the_fallback_plan_drops_them_too():
    only = {**BRIEF, "customer_types": BRIEF["customer_types"][:1]}
    only["product"] = {**BRIEF["product"], "works_with": ["Python", "Docker", "Kubernetes"]}
    plan = fallback_plan(brief(**only), POLICY)
    assert plan.customer_types[0].tech_terms == ["Kubernetes"]
