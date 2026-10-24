"""Usage figures in the persisted extraction summary must match what the
provider was billed for. The summary used to be rebuilt from each task's
final reply, so a retried task, a billed truncated reply and a task the
budget refused all disappeared or were miscounted (the 2026-10-23 Gemini
validation run stored llm_calls=6 for 7 requests). With the run's
LLMCallBudget threaded in, the budget's counters are the record."""

from __future__ import annotations

import uuid

import pytest

from app.db.extraction_result import from_summary_dict, to_summary_dict
from app.domain.extraction import ExtractionPolicy
from app.domain.llm import (
    LLMCallBudget,
    LLMIncompleteResponseError,
    LLMStructuredResult,
)
from app.domain.website_discovery import PageType
from app.schemas.extraction import ExtractionSummarySchema
from app.services.extraction import CompanyExtractionService
from tests.test_extraction_service import _doc

pytestmark = pytest.mark.asyncio


class _BudgetedProvider:
    """Behaves like a real provider towards the budget: reserve before every
    request, record usage after every reply - including a reply it then
    rejects. `plan` lists, per call order, what each task does."""

    def __init__(self, budget: LLMCallBudget, plan: list[str]) -> None:
        self._budget = budget
        self._plan = list(plan)

    async def generate_structured(self, *, system_prompt, source_data, schema):
        step = self._plan.pop(0) if self._plan else "ok"
        attempts = 0
        while True:
            attempts += 1
            try:
                self._budget.reserve()
            except Exception as exc:
                exc.attempts = attempts
                raise
            if step == "retry_then_ok" and attempts == 1:
                self._budget.record(100, 50)  # invalid JSON, billed, retried
                continue
            if step == "truncated":
                self._budget.record(100, 400)
                raise LLMIncompleteResponseError("max tokens", attempts=attempts)
            self._budget.record(100, 20)
            return LLMStructuredResult(
                value=schema(),
                provider="gemini",
                model="gemini-test",
                input_tokens=100,
                output_tokens=20,
                latency_ms=1,
            )


def _documents(count: int):
    return [
        _doc(f"https://acme.com/about-{i}", page_type=PageType.ABOUT, clean_text="Acme. " * 300)
        for i in range(count)
    ]


async def test_summary_usage_matches_the_budget_not_the_task_replies():
    budget = LLMCallBudget(5)
    provider = _BudgetedProvider(budget, ["retry_then_ok", "truncated", "ok", "ok"])
    service = CompanyExtractionService(
        provider=provider,
        research_run_id=uuid.uuid4(),
        policy=ExtractionPolicy(max_concurrent_llm_calls=1),
        call_budget=budget,
    )

    result = await service.extract(_documents(8))
    stats = result.stats

    assert stats.tasks_created > 5  # more tasks than the budget allows
    assert budget.calls == 5
    assert stats.usage_source == "provider_budget"
    # Every billed request, the retry and the truncated reply included.
    assert stats.llm_calls == budget.calls == 5
    assert stats.input_tokens == budget.input_tokens == 500
    assert stats.output_tokens == budget.output_tokens == 50 + 20 + 400 + 20 + 20
    # 4 tasks sent requests (one of them twice); the rest never sent one.
    assert stats.llm_retries == 1
    assert stats.llm_tasks_succeeded == 3
    assert stats.llm_tasks_not_sent == stats.tasks_created - 4
    assert stats.llm_failures == 1 + stats.llm_tasks_not_sent


async def test_without_a_budget_calls_count_tasks_that_reached_the_provider():
    budget = LLMCallBudget(100)
    provider = _BudgetedProvider(budget, ["ok", "truncated"])
    service = CompanyExtractionService(
        provider=provider,
        research_run_id=uuid.uuid4(),
        policy=ExtractionPolicy(max_concurrent_llm_calls=1),
    )

    result = await service.extract(_documents(1))

    assert result.stats.usage_source == "task_results"
    assert result.stats.llm_calls == result.stats.tasks_created
    assert result.stats.llm_tasks_not_sent == 0


async def test_usage_fields_round_trip_through_the_summary():
    budget = LLMCallBudget(3)
    service = CompanyExtractionService(
        provider=_BudgetedProvider(budget, ["retry_then_ok"]),
        research_run_id=uuid.uuid4(),
        policy=ExtractionPolicy(max_concurrent_llm_calls=1),
        call_budget=budget,
    )
    result = await service.extract(_documents(1))

    payload = to_summary_dict(result)
    restored = from_summary_dict(payload)["stats"]
    schema = ExtractionSummarySchema.model_validate(payload)

    assert restored.llm_calls == schema.stats.llm_calls == budget.calls
    assert restored.llm_retries == schema.stats.llm_retries == 1
    assert schema.stats.usage_source == "provider_budget"


async def test_summaries_written_before_the_fix_still_load():
    legacy = {
        "schema_version": 1,
        "fact_count": 0,
        "started_at": "2026-10-23T00:00:00+00:00",
        "completed_at": "2026-10-23T00:00:01+00:00",
        "stats": {
            key: 0
            for key in [
                "documents_considered",
                "documents_selected",
                "chunks_created",
                "tasks_created",
                "llm_calls",
                "llm_retries",
                "llm_failures",
                "facts_candidate",
                "facts_accepted",
                "facts_rejected",
                "facts_deduplicated",
                "conflicts",
                "evidence_candidate",
                "evidence_verified",
                "evidence_rejected",
                "input_tokens",
                "output_tokens",
            ]
        },
        "warnings": [],
    }
    assert from_summary_dict(legacy)["stats"].usage_source == "task_results"
    assert ExtractionSummarySchema.model_validate(legacy).stats.llm_tasks_not_sent == 0
