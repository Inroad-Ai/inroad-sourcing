"""The only place a JobIngestionResult touches JSON. Mirrors
app/db/discovery_result.py's boundary: the domain dataclasses never import
json, and SQLAlchemy only ever sees a plain dict."""

from __future__ import annotations

from typing import Any

from app.domain.job_board import BoardReport, JobIngestionResult


def to_dict(result: JobIngestionResult | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return {
        "schema_version": result.schema_version,
        "status": result.status.value,
        "boards_skipped": result.boards_skipped,
        "boards": [_board_to_dict(board) for board in result.boards],
    }


def _board_to_dict(report: BoardReport) -> dict[str, Any]:
    return {
        "provider": report.provider.value,
        "region": report.region,
        "token": report.token,
        "outcome": report.outcome.value,
        "reason": report.reason.value if report.reason else None,
        "persistence": report.persistence.value,
        "persistence_error": report.persistence_error.value if report.persistence_error else None,
        "entries_seen": report.entries_seen,
        "jobs_normalized": report.jobs_normalized,
        "dropped_malformed": report.dropped_malformed,
        "requests_made": report.requests_made,
        "jobs_closed": report.jobs_closed,
        "absence_counted": report.absence_counted,
    }
