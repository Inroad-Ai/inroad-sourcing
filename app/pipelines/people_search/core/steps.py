"""The stages in order. The job builds the clients and passes them here."""

from __future__ import annotations

from app.domain.llm import LLMCallBudget, StructuredLLMProvider
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.stage import Stage
from app.pipelines.people_search.shared.founder_helpers import PageReads, WebSearch
from app.pipelines.people_search.steps.employer.stage import EmployerStage
from app.pipelines.people_search.steps.gates.removed import NamesCheck
from app.pipelines.people_search.steps.gates.stage import GatesStage
from app.pipelines.people_search.steps.github.stage import GithubStage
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
    names_check: NamesCheck,
    github: GithubStage | None = None,
    plan_llm: StructuredLLMProvider | None = None,
    employer: EmployerStage | None = None,
) -> list[Stage]:
    """`plan_llm` is the plan's own provider, on its own budget; without one
    the plan shares `llm`."""
    stages: list[Stage] = [
        PlanStage(plan_llm or llm, policy),
        SearchStage(search, policy),
        PagesStage(pages, llm, llm_budget, policy),
    ]
    if github is not None:
        stages.append(github)
    stages.append(GatesStage(policy, names_check))
    if employer is not None:
        stages.append(employer)
    return stages
