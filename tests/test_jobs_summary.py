from __future__ import annotations

import json

from app.db import jobs_summary as jobs_summary_db
from app.domain.job_board import (
    ApplyStatus,
    BoardReport,
    JobIngestionResult,
    JobIngestionStatus,
    JobProvider,
    PersistErrorCode,
    ScanOutcome,
    ScanReason,
)
from app.schemas.jobs import JobsSummarySchema


def test_none_stays_none_so_a_disabled_run_has_no_summary():
    assert jobs_summary_db.to_dict(None) is None


def test_summary_is_plain_json_and_round_trips_through_the_response_schema():
    report = BoardReport(
        provider=JobProvider.LEVER,
        region="eu",
        token="acme",
        outcome=ScanOutcome.INCOMPLETE,
        reason=ScanReason.PAGE_LIMIT_REACHED,
        persistence=ApplyStatus.APPLIED,
        entries_seen=10,
        jobs_normalized=9,
        dropped_malformed=1,
        requests_made=3,
        jobs_closed=0,
        absence_counted=False,
    )
    payload = jobs_summary_db.to_dict(
        JobIngestionResult(JobIngestionStatus.PARTIAL, [report], boards_skipped=2)
    )

    assert payload is not None
    json.dumps(payload)  # must be serializable for the JSONB column
    parsed = JobsSummarySchema.model_validate(payload)
    assert (parsed.status, parsed.boards_skipped) == ("partial", 2)
    assert (parsed.boards[0].provider, parsed.boards[0].reason) == ("lever", "page_limit_reached")
    assert type(payload["boards"][0]["outcome"]) is str  # plain str, not an enum member


def test_persistence_error_is_reported_and_older_summaries_still_parse():
    report = BoardReport(
        provider=JobProvider.GREENHOUSE,
        region="global",
        token="acme",
        outcome=ScanOutcome.COMPLETE,
        reason=None,
        persistence=ApplyStatus.PERSIST_FAILED,
        persistence_error=PersistErrorCode.LOCK_TIMEOUT,
    )
    payload = jobs_summary_db.to_dict(JobIngestionResult(JobIngestionStatus.FAILED, [report]))
    assert payload["boards"][0]["persistence_error"] == "lock_timeout"
    json.dumps(payload)
    assert JobsSummarySchema.model_validate(payload).boards[0].persistence_error == "lock_timeout"

    older = {
        **payload,
        "boards": [{k: v for k, v in payload["boards"][0].items() if k != "persistence_error"}],
    }
    assert JobsSummarySchema.model_validate(older).boards[0].persistence_error is None

    healthy = BoardReport(
        provider=JobProvider.LEVER,
        region="global",
        token="x",
        outcome=ScanOutcome.COMPLETE,
        reason=None,
        persistence=ApplyStatus.APPLIED,
    )
    assert (
        jobs_summary_db.to_dict(JobIngestionResult(JobIngestionStatus.OK, [healthy]))["boards"][0][
            "persistence_error"
        ]
        is None
    )
