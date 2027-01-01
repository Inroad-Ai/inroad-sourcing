"""The stages a customer search runs, in order. A new stage is a module here
with a class that satisfies Stage, added to default_stages()."""

from __future__ import annotations

from collections.abc import Sequence

from app.domain.llm import StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.reuse import Reuse
from app.pipelines.founder_customers.core.stage import Stage
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.sources.base import LeadSource
from app.pipelines.founder_customers.steps.companies.stage import CandidateStage
from app.pipelines.founder_customers.steps.competitors.stage import CompetitorStage
from app.pipelines.founder_customers.steps.contacts.stage import ContactStage
from app.pipelines.founder_customers.steps.gather.stage import GatherStage
from app.pipelines.founder_customers.steps.given.stage import GivenStage
from app.pipelines.founder_customers.steps.groups.stage import GroupStage
from app.pipelines.founder_customers.steps.investors.stage import InvestorStage, PortfolioLists
from app.pipelines.founder_customers.steps.one_list.stage import (
    LinkReader,
    OneListStage,
    OwnDataBoosts,
)
from app.pipelines.founder_customers.steps.places.stage import PlaceStage
from app.pipelines.founder_customers.steps.places.types import PlaceReader
from app.pipelines.founder_customers.steps.places.web import WebPlaces
from app.pipelines.founder_customers.steps.plan.stage import PlanStage
from app.pipelines.founder_customers.steps.research.people import PeopleReader
from app.pipelines.founder_customers.steps.research.site_reader import Sites
from app.pipelines.founder_customers.steps.research.stage import ResearchStage


def short_stages(
    *,
    llm: StructuredLLMProvider | None,
    search: WebSearch | None,
    policy: CustomerSearchPolicy,
    plan_llm: StructuredLLMProvider | None = None,
    sites: Sites | None = None,
    deciding_llm: StructuredLLMProvider | None = None,
    people: PeopleReader | None = None,
    investor_llm: StructuredLLMProvider | None = None,
    investor_search: WebSearch | None = None,
    portfolios: PortfolioLists | None = None,
) -> dict[str, list[Stage]]:
    """The stages of a search the founder asked for one thing of, by the
    brief's task. The same stages as a full search, only fewer."""
    return {
        "competitors": [PlanStage(plan_llm or llm, policy), CompetitorStage(search, llm, policy)],
        "investors": [InvestorStage(investor_search, investor_llm or llm, portfolios, policy)],
        "check": [
            GivenStage(),
            ResearchStage(sites, deciding_llm or llm, policy, people),
            ContactStage(),
        ],
    }


def default_stages(
    *,
    llm: StructuredLLMProvider | None,
    search: WebSearch | None,
    plan_llm: StructuredLLMProvider | None = None,
    policy: CustomerSearchPolicy,
    lead_sources: Sequence[LeadSource] = (),
    boosts: OwnDataBoosts | None = None,
    place_reader: PlaceReader | None = None,
    sessions: Sessions | None = None,
    sites: Sites | None = None,
    links: LinkReader | None = None,
    deciding_llm: StructuredLLMProvider | None = None,
    investor_llm: StructuredLLMProvider | None = None,
    website_search: WebSearch | None = None,
    people: PeopleReader | None = None,
    investor_search: WebSearch | None = None,
    portfolios: PortfolioLists | None = None,
    reuse: Reuse | None = None,
) -> list[Stage]:
    return [
        PlanStage(plan_llm or llm, policy),
        CompetitorStage(search, llm, policy, reuse),
        GatherStage(
            [
                CandidateStage(lead_sources, policy),
                PlaceStage(place_reader, sessions, policy, WebPlaces(search, llm, policy)),
                GroupStage(search, llm, policy),
                InvestorStage(investor_search, investor_llm or llm, portfolios, policy),
            ]
        ),
        OneListStage(boosts, links, website_search, policy),
        ResearchStage(sites, deciding_llm or llm, policy, people),
        ContactStage(),
    ]
