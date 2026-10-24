"""API response shape for a persisted extraction summary. Deliberately
bounded - never includes facts, evidence excerpts, prompts, or raw LLM
responses. Mirrors app/db/extraction_result.py's to_summary_dict field for
field. No facts/evidence endpoint exists yet - a dedicated intelligence
endpoint can be added later when a consumer actually needs the raw
records; this stays speculative-API-free per CLAUDE.md's "don't get ahead
of the task"."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from app.domain.extraction import ExtractionWarningCode, ExtractorType, FactType


class ExtractionWarningSchema(BaseModel):
    code: ExtractionWarningCode
    message: str
    fact_type: FactType | None = None
    identity_key: str | None = None
    task_id: str | None = None
    extractor: ExtractorType | None = None  # absent in summaries written before it


class ExtractionStatsSchema(BaseModel):
    documents_considered: int
    documents_selected: int
    chunks_created: int
    tasks_created: int
    llm_calls: int
    llm_retries: int
    llm_failures: int
    facts_candidate: int
    facts_accepted: int
    facts_rejected: int
    facts_deduplicated: int
    conflicts: int
    evidence_candidate: int
    evidence_verified: int
    evidence_rejected: int
    input_tokens: int | None
    output_tokens: int | None
    # Defaults: summaries persisted before these fields existed.
    llm_tasks_succeeded: int = 0
    llm_tasks_not_sent: int = 0
    usage_source: str = "task_results"


class ExtractionSummarySchema(BaseModel):
    schema_version: int
    fact_count: int
    started_at: datetime
    completed_at: datetime
    stats: ExtractionStatsSchema
    warnings: list[ExtractionWarningSchema]
