"""The only place a CompanyExtractionResult summary touches JSON. Mirrors
app/db/crawl_result.py's to_summary_dict/from_summary_dict boundary. Only
the summary (stats, warnings, timestamps) is persisted here, in
sourcing.research_runs.extraction_summary - the facts/evidence themselves
live in sourcing.structured_facts/sourcing.evidence_excerpts, never
duplicated into this JSONB blob."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.domain.extraction import (
    EXTRACTION_SCHEMA_VERSION,
    CompanyExtractionResult,
    ExtractionStats,
    ExtractionWarning,
    ExtractionWarningCode,
)


def to_summary_dict(result: CompanyExtractionResult) -> dict[str, Any]:
    return {
        "schema_version": result.schema_version,
        "fact_count": len(result.facts),
        "started_at": result.started_at.isoformat(),
        "completed_at": result.completed_at.isoformat(),
        "stats": {
            "documents_considered": result.stats.documents_considered,
            "documents_selected": result.stats.documents_selected,
            "chunks_created": result.stats.chunks_created,
            "tasks_created": result.stats.tasks_created,
            "llm_calls": result.stats.llm_calls,
            "llm_retries": result.stats.llm_retries,
            "llm_failures": result.stats.llm_failures,
            "facts_candidate": result.stats.facts_candidate,
            "facts_accepted": result.stats.facts_accepted,
            "facts_rejected": result.stats.facts_rejected,
            "facts_deduplicated": result.stats.facts_deduplicated,
            "conflicts": result.stats.conflicts,
            "evidence_candidate": result.stats.evidence_candidate,
            "evidence_verified": result.stats.evidence_verified,
            "evidence_rejected": result.stats.evidence_rejected,
            "input_tokens": result.stats.input_tokens,
            "output_tokens": result.stats.output_tokens,
            "llm_tasks_succeeded": result.stats.llm_tasks_succeeded,
            "llm_tasks_not_sent": result.stats.llm_tasks_not_sent,
            "usage_source": result.stats.usage_source,
        },
        "warnings": [
            {
                "code": w.code.value,
                "message": w.message,
                "fact_type": w.fact_type.value if w.fact_type else None,
                "identity_key": w.identity_key,
                "task_id": w.task_id,
                "extractor": w.extractor.value if w.extractor else None,
            }
            for w in result.warnings
        ],
    }


def from_summary_dict(payload: dict[str, Any]) -> dict[str, Any]:
    """Reconstructs the summary fields only (not a full
    CompanyExtractionResult, which also needs `facts` - callers that need
    the facts/evidence read them from sourcing.structured_facts/
    sourcing.evidence_excerpts via app/db/structured_fact.py and
    app/db/evidence_excerpt.py)."""
    version = payload.get("schema_version", 1)
    if version != EXTRACTION_SCHEMA_VERSION:
        raise ValueError(f"unsupported extraction summary schema_version: {version!r}")

    from app.domain.extraction import ExtractorType, FactType

    stats_payload = payload["stats"]
    stats = ExtractionStats(
        documents_considered=stats_payload["documents_considered"],
        documents_selected=stats_payload["documents_selected"],
        chunks_created=stats_payload["chunks_created"],
        tasks_created=stats_payload["tasks_created"],
        llm_calls=stats_payload["llm_calls"],
        llm_retries=stats_payload["llm_retries"],
        llm_failures=stats_payload["llm_failures"],
        facts_candidate=stats_payload["facts_candidate"],
        facts_accepted=stats_payload["facts_accepted"],
        facts_rejected=stats_payload["facts_rejected"],
        facts_deduplicated=stats_payload["facts_deduplicated"],
        conflicts=stats_payload["conflicts"],
        evidence_candidate=stats_payload["evidence_candidate"],
        evidence_verified=stats_payload["evidence_verified"],
        evidence_rejected=stats_payload["evidence_rejected"],
        input_tokens=stats_payload["input_tokens"],
        output_tokens=stats_payload["output_tokens"],
        # Absent from summaries written before usage came from the budget.
        llm_tasks_succeeded=stats_payload.get("llm_tasks_succeeded", 0),
        llm_tasks_not_sent=stats_payload.get("llm_tasks_not_sent", 0),
        usage_source=stats_payload.get("usage_source", "task_results"),
    )
    warnings = [
        ExtractionWarning(
            code=ExtractionWarningCode(w["code"]),
            message=w["message"],
            fact_type=FactType(w["fact_type"]) if w["fact_type"] else None,
            identity_key=w["identity_key"],
            task_id=w["task_id"],
            extractor=ExtractorType(w["extractor"]) if w.get("extractor") else None,
        )
        for w in payload["warnings"]
    ]
    return {
        "schema_version": version,
        "fact_count": payload["fact_count"],
        "started_at": datetime.fromisoformat(payload["started_at"]),
        "completed_at": datetime.fromisoformat(payload["completed_at"]),
        "stats": stats,
        "warnings": warnings,
    }
