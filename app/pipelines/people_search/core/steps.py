"""The stages in order. The job builds the clients and passes them here."""

from __future__ import annotations

from app.domain.llm import LLMCallBudget, StructuredLLMProvider
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.stage import Stage
from app.pipelines.people_search.shared.founder_helpers import PageReads, WebSearch
from app.pipelines.people_search.steps.gates.stage import GatesStage
from app.pipelines.people_search.steps.pages.stage import PagesStage
from app.pipelines.people_search.steps.plan.stage import PlanStage
from app.pipelines.people_search.steps.search.stage import SearchStage


def default_stages(
    *,
    llm: StructuredLLMProvider | None,
    llm_budget: LLMCallBudget,
    search: WebSearch | None,
    pages: PageReads | None,
    policy: PeopleSearchPolicy,
) -> list[Stage]:
    return [
        PlanStage(llm, policy),
        SearchStage(search, policy),
        PagesStage(pages, llm, llm_budget, policy),
        GatesStage(policy),
    ]
