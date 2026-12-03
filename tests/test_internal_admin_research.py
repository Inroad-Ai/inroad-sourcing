from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from app.services.internal_admin_research import build_detail

_T0 = datetime(2026, 11, 10, 7, 40, 18, tzinfo=UTC)


def _run(**overrides):
    values = {
        "id": uuid4(),
        "domain": "example.com",
        "caller_service": "inroad-api",
        "status": "completed",
        "attempt": 1,
        "error_code": None,
        "error_message": None,
        "created_at": _T0,
        "started_at": _T0.replace(second=19),
        "completed_at": _T0.replace(second=22),
        "discovery_result": {
            "discovered_at": _T0.replace(second=20).isoformat(),
            "pages": [{"url": "https://example.com", "body": "never exposed"}],
            "stats": {"requests_made": 3, "limits_hit": []},
            "warnings": ["sitemap unreachable"],
        },
        "crawl_summary": {
            "started_at": _T0.replace(second=20).isoformat(),
            "completed_at": _T0.replace(second=21).isoformat(),
            "document_count": 1,
            "stats": {"fetched_pages": 1, "failed_pages": 0},
            "warnings": [],
            "augmentation": {"calls": 2, "gaps": ["thin home page"], "refused": ["no hit"]},
        },
        "extraction_summary": {
            "started_at": _T0.replace(second=21).isoformat(),
            "completed_at": _T0.replace(second=21, microsecond=500000).isoformat(),
            "fact_count": 0,
            "stats": {"llm_calls": 0},
            "warnings": [],
        },
        "jobs_summary": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_completed_run_reports_each_stage_with_its_duration():
    detail = build_detail(_run())

    stages = {stage.key: stage for stage in detail.stages}
    assert [stage.key for stage in detail.stages] == [
        "queue",
        "discovery",
        "crawl",
        "gap_fill",
        "extraction",
        "jobs",
        "save",
    ]
    assert stages["queue"].duration_ms == 1000
    assert stages["crawl"].duration_ms == 1000
    assert stages["extraction"].duration_ms == 500
    assert stages["discovery"].stats["pages_listed"] == 1
    assert stages["discovery"].stats["limits_hit"] == 0
    assert stages["discovery"].warnings == ["sitemap unreachable"]
    assert stages["gap_fill"].notes == ["Gap: thin home page", "Refused: no hit"]
    assert stages["jobs"].status == "skipped"
    assert detail.duration_ms == 4000
    assert "never exposed" not in detail.model_dump_json()


def test_failed_run_marks_the_stage_where_it_stopped():
    detail = build_detail(
        _run(
            status="failed",
            error_code="crawl_failed",
            error_message="The company site could not be read.",
            completed_at=_T0.replace(second=25),
            crawl_summary=None,
            extraction_summary=None,
        )
    )

    stages = {stage.key: stage for stage in detail.stages}
    assert stages["discovery"].status == "completed"
    assert stages["crawl"].status == "failed"
    assert stages["crawl"].notes[0] == "crawl_failed"
    assert stages["extraction"].status == "not_reached"
    assert stages["save"].status == "not_reached"
