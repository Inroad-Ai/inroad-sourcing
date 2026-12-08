"""CompanyExtractionService: source documents -> plan -> chunk -> extract
concurrently within budget -> validate -> verify evidence -> deduplicate ->
CompanyExtractionResult. Takes list[CleanDocument] directly - no DB
round trip, no persisted source_documents required as input (see
app/services/company_research.py's docstring on why CleanDocument already
has everything this needs).

Concurrency: a FIXED-SIZE worker pool (exactly
policy.max_concurrent_llm_calls coroutines) consuming from a queue
populated once with an already-capped task list - same rationale as
app/crawl/controlled_crawler.py's ControlledCrawler (see its module
docstring): bounds both scheduled work and in-flight LLM calls
independently, rather than creating one coroutine per task and gating
only the in-flight count with a semaphore."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime

from app.domain.evidence import verify_evidence
from app.domain.extraction import (
    DEFAULT_EXTRACTION_POLICY,
    CandidateFact,
    CompanyExtractionResult,
    ExtractionPolicy,
    ExtractionStats,
    ExtractionTask,
    ExtractionWarning,
    ExtractionWarningCode,
    ExtractorType,
    VerifiedEvidence,
    assign_source_document_id,
)
from app.domain.extraction import (
    identity_key as compute_identity_key,
)
from app.domain.fact_resolution import is_plausible, resolve_facts
from app.domain.llm import (
    LLMBudgetExceededError,
    LLMCallBudget,
    LLMError,
    LLMIncompleteResponseError,
    LLMInputTooLargeError,
    LLMInvalidResponseError,
    StructuredLLMProvider,
)
from app.domain.website_crawl import CleanDocument
from app.extraction.extractors import SCHEMA_FOR_EXTRACTOR, to_candidate_facts
from app.extraction.planner import plan_tasks
from app.extraction.prompts import system_prompt_for

logger = logging.getLogger(__name__)

# A per-worker-slot multiple for queue capacity - bounds memory without
# making producers wait on every single put. Same constant/rationale as
# ControlledCrawler's _QUEUE_CAPACITY_MULTIPLIER.
_QUEUE_CAPACITY_MULTIPLIER = 4


class _TaskOutcome:
    __slots__ = (
        "task",
        "candidates",
        "input_tokens",
        "output_tokens",
        "provider",
        "model",
        "error",
        "sent",
    )

    def __init__(
        self,
        task: ExtractionTask,
        candidates: list[CandidateFact] | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        provider: str | None = None,
        model: str | None = None,
        error: str | None = None,
        sent: bool = True,
    ) -> None:
        self.task = task
        self.candidates = candidates or []
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.provider = provider
        self.model = model
        self.error = error
        # False when the provider refused the task before sending anything.
        self.sent = sent


class CompanyExtractionService:
    def __init__(
        self,
        *,
        provider: StructuredLLMProvider,
        research_run_id: uuid.UUID,
        policy: ExtractionPolicy = DEFAULT_EXTRACTION_POLICY,
        call_budget: LLMCallBudget | None = None,
    ) -> None:
        self._provider = provider
        self._research_run_id = research_run_id
        self._policy = policy
        # The run's budget, which the provider reserves and records on every
        # request. When given, it is the source of the usage figures.
        self._budget = call_budget

    async def extract(
        self,
        documents: list[CleanDocument],
        *,
        skip: frozenset[ExtractorType] = frozenset(),
    ) -> CompanyExtractionResult:
        """`skip`: extractors an earlier run still answers (research_memory)."""
        started_at = datetime.now(UTC)
        stats = ExtractionStats(documents_considered=len(documents))
        warnings: list[ExtractionWarning] = []

        document_ids = {
            doc.normalized_url: assign_source_document_id(self._research_run_id, doc.normalized_url)
            for doc in documents
        }

        tasks, chunks_created = plan_tasks(
            documents, document_ids=document_ids, policy=self._policy
        )
        tasks = [task for task in tasks if task.extractor_type not in skip]
        stats.chunks_created = chunks_created
        stats.tasks_created = len(tasks)
        stats.documents_selected = len({t.chunk.source_document_id for t in tasks})

        if not tasks:
            return CompanyExtractionResult(
                facts=[],
                started_at=started_at,
                completed_at=datetime.now(UTC),
                stats=stats,
                warnings=warnings,
                document_ids=document_ids,
            )

        # Filled as tasks finish, so what completed before the deadline
        # survives it; each entry is a whole, schema-validated reply.
        finished: list[_TaskOutcome] = []
        try:
            async with asyncio.timeout(self._policy.overall_extraction_deadline_seconds):
                await self._run_tasks(tasks, stats=stats, outcomes=finished)
        except TimeoutError:
            # Per unfinished extractor, so its category reads as not collected
            # rather than "the pages stated nothing".
            done = {id(outcome.task) for outcome in finished}
            unfinished: list[ExtractorType | None] = [
                *sorted({t.extractor_type for t in tasks if id(t) not in done})
            ]
            for extractor in unfinished or [None]:
                warnings.append(
                    ExtractionWarning(
                        code=ExtractionWarningCode.DEADLINE_EXCEEDED,
                        message="overall extraction deadline exceeded; using partial results",
                        extractor=extractor,
                    )
                )
        outcomes = list(finished)

        candidates_with_identity: list[tuple[CandidateFact, str, list[VerifiedEvidence]]] = []
        chunk_by_id = {t.chunk.chunk_id: t.chunk for t in tasks}
        provider_name = "anthropic"
        model_name = ""

        for outcome in outcomes:
            if outcome.error is not None:
                stats.llm_failures += 1
                if not outcome.sent:
                    stats.llm_tasks_not_sent += 1
                warnings.append(
                    ExtractionWarning(
                        code=ExtractionWarningCode.PROVIDER_FAILURE,
                        message=outcome.error,
                        task_id=outcome.task.task_id,
                        extractor=outcome.task.extractor_type,
                    )
                )
                continue

            stats.llm_tasks_succeeded += 1
            if outcome.provider:
                provider_name = outcome.provider
            if outcome.model:
                model_name = outcome.model
            if outcome.input_tokens is not None:
                stats.input_tokens = (stats.input_tokens or 0) + outcome.input_tokens
            if outcome.output_tokens is not None:
                stats.output_tokens = (stats.output_tokens or 0) + outcome.output_tokens

            for candidate in outcome.candidates:
                stats.facts_candidate += 1
                chunk = chunk_by_id[candidate.chunk_id]
                verified_evidence: list[VerifiedEvidence] = []
                for ref in candidate.evidence:
                    stats.evidence_candidate += 1
                    verified = verify_evidence(ref, chunk=chunk, policy=self._policy)
                    if verified is None:
                        stats.evidence_rejected += 1
                        continue
                    stats.evidence_verified += 1
                    verified_evidence.append(verified)

                if not verified_evidence:
                    stats.facts_rejected += 1
                    warnings.append(
                        ExtractionWarning(
                            code=ExtractionWarningCode.UNSUPPORTED_FACT,
                            message="no verified evidence supporting candidate fact",
                            fact_type=candidate.fact_type,
                        )
                    )
                    continue

                if not is_plausible(candidate.fact_type, candidate.value):
                    stats.facts_rejected += 1
                    continue
                name = candidate.value.get("name")
                text = candidate.value.get("text")
                key = compute_identity_key(candidate.fact_type, text=text, name=name)
                candidates_with_identity.append((candidate, key, verified_evidence))
                stats.facts_accepted += 1

        self._record_usage(stats)

        validated, conflict_warnings = resolve_facts(
            candidates_with_identity, provider=provider_name, model=model_name
        )
        warnings.extend(conflict_warnings)
        stats.conflicts = len(conflict_warnings)
        stats.facts_deduplicated = stats.facts_accepted - len(validated)

        return CompanyExtractionResult(
            facts=validated,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            stats=stats,
            warnings=warnings,
            document_ids=document_ids,
        )

    def _record_usage(self, stats: ExtractionStats) -> None:
        """Task outcomes see only each task's final reply, so they miss
        retries and billed failures (a truncated or invalid reply). The
        budget saw every request; with one, its figures are the record."""
        tasks_sent = stats.llm_tasks_succeeded + stats.llm_failures - stats.llm_tasks_not_sent
        if self._budget is None:
            stats.llm_calls = tasks_sent
            return
        stats.usage_source = "provider_budget"
        stats.llm_calls = self._budget.calls
        stats.llm_retries = max(0, self._budget.calls - tasks_sent)
        stats.input_tokens = self._budget.input_tokens
        stats.output_tokens = self._budget.output_tokens

    async def _run_tasks(
        self,
        tasks: list[ExtractionTask],
        *,
        stats: ExtractionStats,
        outcomes: list[_TaskOutcome],
    ) -> list[_TaskOutcome]:
        queue: asyncio.Queue[ExtractionTask] = asyncio.Queue(
            maxsize=self._policy.max_concurrent_llm_calls * _QUEUE_CAPACITY_MULTIPLIER
        )
        outcomes_lock = asyncio.Lock()
        worker_count = max(1, min(self._policy.max_concurrent_llm_calls, len(tasks)))

        async def worker() -> None:
            while True:
                task = await queue.get()
                try:
                    outcome = await self._run_single_task(task)
                    async with outcomes_lock:
                        outcomes.append(outcome)
                finally:
                    queue.task_done()

        workers = [asyncio.create_task(worker()) for _ in range(worker_count)]

        async def produce() -> None:
            for task in tasks:
                await queue.put(task)
            await queue.join()
            for w in workers:
                w.cancel()

        try:
            await produce()
            await asyncio.gather(*workers, return_exceptions=True)
        except asyncio.CancelledError:
            for w in workers:
                w.cancel()
            raise

        return outcomes

    async def _run_single_task(self, task: ExtractionTask) -> _TaskOutcome:
        schema = SCHEMA_FOR_EXTRACTOR[task.extractor_type]
        system_prompt = system_prompt_for(task.extractor_type)
        try:
            result = await self._provider.generate_structured(
                system_prompt=system_prompt, source_data=task.chunk.text, schema=schema
            )
        except LLMIncompleteResponseError as exc:
            return _TaskOutcome(task, error=f"truncated: {exc}")
        except LLMInvalidResponseError as exc:
            return _TaskOutcome(task, error=f"invalid response: {exc}")
        except LLMError as exc:
            return _TaskOutcome(
                task, error=f"provider failure: {exc}", sent=not _refused_before_sending(exc)
            )

        candidates = to_candidate_facts(task, result.value)
        return _TaskOutcome(
            task,
            candidates=candidates,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            provider=result.provider,
            model=result.model,
        )


def _refused_before_sending(exc: LLMError) -> bool:
    """Budget and input-size refusals happen before the request; on a first
    attempt that means the task sent nothing at all."""
    refused = isinstance(exc, (LLMBudgetExceededError, LLMInputTooLargeError))
    return refused and (exc.attempts or 1) <= 1
