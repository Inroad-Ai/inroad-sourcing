"""Stage-by-stage diagnostics for one research run, for the admin console.

Only counters, timestamps, warnings and short planner notes leave this
module; page text, facts and evidence never do.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db import admin_reads
from app.models.research_run import ResearchRun
from app.schemas.internal_admin import (
    AdminResearchRunDetail,
    AdminResearchStage,
    AdminStageStatus,
)

_MAX_TEXT = 300
_MAX_ITEMS = 25


async def research_run_detail(db: AsyncSession, *, run_id: UUID) -> AdminResearchRunDetail:
    run = await admin_reads.research_run(db, run_id=run_id)
    if run is None:
        raise AppError("admin_run_not_found", "Run was not found.", status_code=404)
    return build_detail(run)


def build_detail(run: ResearchRun) -> AdminResearchRunDetail:
    discovery = run.discovery_result if isinstance(run.discovery_result, dict) else None
    crawl = run.crawl_summary if isinstance(run.crawl_summary, dict) else None
    extraction = run.extraction_summary if isinstance(run.extraction_summary, dict) else None
    jobs = run.jobs_summary if isinstance(run.jobs_summary, dict) else None

    discovered_at = _when(discovery.get("discovered_at")) if discovery else None
    crawl_start = _when(crawl.get("started_at")) if crawl else None
    crawl_end = _when(crawl.get("completed_at")) if crawl else None
    extract_start = _when(extraction.get("started_at")) if extraction else None
    extract_end = _when(extraction.get("completed_at")) if extraction else None

    stages = [
        _stage(
            "queue",
            "Waiting for a worker",
            reached=run.started_at is not None,
            started_at=run.created_at,
            finished_at=run.started_at,
            stats={"attempts": run.attempt},
        ),
        _stage(
            "discovery",
            "Website discovery",
            reached=discovery is not None,
            started_at=run.started_at,
            finished_at=discovered_at,
            stats={
                **_scalars(discovery.get("stats") if discovery else None),
                "pages_listed": len(discovery.get("pages") or []) if discovery else None,
            },
            warnings=_texts(discovery.get("warnings") if discovery else None),
        ),
        _stage(
            "crawl",
            "Crawl company site",
            reached=crawl is not None,
            started_at=crawl_start,
            finished_at=crawl_end,
            stats={
                **_scalars(crawl.get("stats") if crawl else None),
                "documents": crawl.get("document_count") if crawl else None,
            },
            warnings=_texts(crawl.get("warnings") if crawl else None),
        ),
    ]
    augmentation = crawl.get("augmentation") if crawl else None
    if isinstance(augmentation, dict):
        stages.append(
            _stage(
                "gap_fill",
                "Olostep gap-fill",
                reached=True,
                stats=_scalars(augmentation),
                notes=[f"Gap: {gap}" for gap in _texts(augmentation.get("gaps"))]
                + [f"Refused: {item}" for item in _texts(augmentation.get("refused"))],
            )
        )
    stages.append(
        _stage(
            "extraction",
            "LLM extraction",
            reached=extraction is not None,
            started_at=extract_start,
            finished_at=extract_end,
            stats={
                **_scalars(extraction.get("stats") if extraction else None),
                "facts": extraction.get("fact_count") if extraction else None,
            },
            warnings=_texts(extraction.get("warnings") if extraction else None),
        )
    )
    stages.append(_jobs_stage(jobs, run))
    stages.append(
        _stage(
            "save",
            "Save results",
            reached=run.status == "completed",
            started_at=extract_end or crawl_end,
            finished_at=run.completed_at if run.status == "completed" else None,
        )
    )
    _mark_unreached(stages, run)
    return AdminResearchRunDetail(
        id=run.id,
        domain=run.domain,
        caller_service=run.caller_service,
        status=run.status,
        attempt=run.attempt,
        error_code=run.error_code,
        error_message=_text(run.error_message),
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        duration_ms=_duration(run.created_at, run.completed_at),
        stages=stages,
    )


def _jobs_stage(jobs: dict[str, Any] | None, run: ResearchRun) -> AdminResearchStage:
    if jobs is None:
        return AdminResearchStage(
            key="jobs",
            label="Job board ingestion",
            status="skipped" if run.status == "completed" else "not_reached",
            notes=["No job board result was recorded (ingestion off or no board found)."],
        )
    boards = [board for board in jobs.get("boards") or [] if isinstance(board, dict)]
    notes = [
        _text(
            f"{board.get('provider')}: {board.get('outcome')}"
            + (f" ({board.get('reason')})" if board.get("reason") else "")
            + (
                f", persistence {board.get('persistence_error')}"
                if board.get("persistence_error")
                else ""
            )
        )
        or ""
        for board in boards[:_MAX_ITEMS]
    ]
    return AdminResearchStage(
        key="jobs",
        label="Job board ingestion",
        status="completed",
        stats={
            "result": _text(jobs.get("status")),
            "boards": len(boards),
            "boards_skipped": jobs.get("boards_skipped")
            if isinstance(jobs.get("boards_skipped"), int)
            else None,
            "jobs_normalized": sum(int(board.get("jobs_normalized") or 0) for board in boards),
        },
        notes=notes,
    )


def _stage(
    key: str,
    label: str,
    *,
    reached: bool,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    stats: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    notes: list[str] | None = None,
) -> AdminResearchStage:
    return AdminResearchStage(
        key=key,
        label=label,
        status="completed" if reached else "not_reached",
        started_at=started_at,
        finished_at=finished_at if reached else None,
        duration_ms=_duration(started_at, finished_at) if reached else None,
        stats={name: value for name, value in (stats or {}).items() if value is not None},
        warnings=warnings or [],
        notes=notes or [],
    )


def _mark_unreached(stages: list[AdminResearchStage], run: ResearchRun) -> None:
    """The first stage a failed or live run never finished is where it stopped."""
    status: AdminStageStatus | None = {
        "failed": "failed",
        "running": "running",
        "pending": "pending",
    }.get(run.status)  # type: ignore[assignment]
    if status is None:
        return
    for stage in stages:
        if stage.status == "not_reached":
            stage.status = status
            if status == "failed":
                stage.notes = [
                    text for text in (run.error_code, _text(run.error_message)) if text
                ] + stage.notes
            return


def _scalars(data: Any) -> dict[str, int | float | bool | str | None]:
    if not isinstance(data, dict):
        return {}
    out: dict[str, int | float | bool | str | None] = {}
    for name, value in data.items():
        short_text = isinstance(value, str) and len(value) <= _MAX_TEXT
        if value is None or short_text or isinstance(value, bool | int | float):
            out[str(name)] = value
        elif isinstance(value, list) and all(isinstance(item, str) for item in value):
            out[str(name)] = len(value)
    return out


def _texts(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [text for value in values[:_MAX_ITEMS] if (text := _text(value))]


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:_MAX_TEXT] if text else None


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _duration(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    return max(0, round((end - start).total_seconds() * 1000))
