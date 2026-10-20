from __future__ import annotations

import json

from app.db import jobs_summary as jobs_summary_db
from app.domain.job_board import (
    ApplyStatus,
    BoardReport,
    JobIngestionResult,
    JobIngestionStatus,
    JobProvider,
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
