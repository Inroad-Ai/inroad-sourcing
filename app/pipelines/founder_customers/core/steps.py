"""The stages a customer search runs, in order. A new stage is a module here
with a class that satisfies Stage, added to default_stages()."""

from __future__ import annotations

from collections.abc import Sequence

from app.domain.llm import StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.stage import Stage
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.sources.base import LeadSource
from app.pipelines.founder_customers.steps.companies.stage import CandidateStage, OwnDataBoosts
from app.pipelines.founder_customers.steps.competitors.stage import CompetitorStage
from app.pipelines.founder_customers.steps.contacts.stage import ContactStage
from app.pipelines.founder_customers.steps.gather.stage import GatherStage
from app.pipelines.founder_customers.steps.groups.stage import GroupStage
from app.pipelines.founder_customers.steps.places.stage import PlaceStage
from app.pipelines.founder_customers.steps.places.types import PlaceReader
from app.pipelines.founder_customers.steps.plan.stage import PlanStage
from app.pipelines.founder_customers.steps.research.site_reader import Sites
from app.pipelines.founder_customers.steps.research.stage import ResearchStage
from app.pipelines.founder_customers.steps.websites.stage import LinkReader, WebsiteStage


def default_stages(
    *,
    llm: StructuredLLMProvider | None,
    search: WebSearch | None,
    policy: CustomerSearchPolicy,
    lead_sources: Sequence[LeadSource] = (),
    boosts: OwnDataBoosts | None = None,
    place_reader: PlaceReader | None = None,
    sessions: Sessions | None = None,
    sites: Sites | None = None,
    links: LinkReader | None = None,
    deciding_llm: StructuredLLMProvider | None = None,
) -> list[Stage]:
    return [
        PlanStage(llm, policy),
        CompetitorStage(search, llm, policy),
        GatherStage(
            [
                CandidateStage(lead_sources, boosts, policy),
                PlaceStage(place_reader, sessions, policy),
                GroupStage(search, llm, policy),
            ]
        ),
        WebsiteStage(links, policy),
        ResearchStage(sites, deciding_llm or llm, policy),
        ContactStage(),
    ]
