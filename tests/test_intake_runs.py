"""Run records of the scheduled sources (app/jobs/intake_runs.py), and how the
admin panel's source list explains what happened."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.admin_panel import queries
from app.admin_panel.reasons import reason_text
from app.admin_panel.sources import every_source, schedule_text
from app.core import intake_log
from app.core.settings import settings
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signals import SignalFailureCode
from app.domain.website_discovery import DiscoveryFailureReason
from app.jobs import intake_runs
from app.jobs.register_common import log_outcome
from app.jobs.worker import WorkerSettings
from app.models.intake_run import IntakeRun
from app.net.fetcher import FetchError
from app.services.register_intake import IntakeOutcome
from tests.signal_db_helpers import batch, new_run
from tests.signal_db_helpers import leased as leased_run

pytestmark = pytest.mark.asyncio

NOW = datetime.now(UTC)
WEEK_AGO = NOW - timedelta(days=7)
# Crons that read no outside source: sweeps, clean-up, and work with its own run table.
NOT_SOURCES = {
    "clear_stale_job_descriptions",
    "start_industry_refreshes",
    "project_opportunities",
}


class _Session:
    """The test's session, left open and uncommitted for its rollback."""

    def __init__(self, db) -> None:
        self._db = db

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    def __getattr__(self, name: str):
        return getattr(self._db, name)

    async def commit(self) -> None:
        await self._db.flush()


@pytest.fixture
def recorded(db_session, monkeypatch):
    monkeypatch.setattr(intake_runs, "async_session_factory", lambda: _Session(db_session))
    monkeypatch.setattr(settings, "hn_intake_enabled", True)

    async def run(body, ctx: dict | None = None) -> list[IntakeRun]:
        job = intake_runs.tracked("testzz", label="T", group="G", flag="hn_intake_enabled")(body)
        await job({intake_runs.RECORD: True} if ctx is None else ctx)
        rows = await db_session.scalars(select(IntakeRun).where(IntakeRun.source == "testzz"))
        return list(rows)

    return run


async def test_a_clean_run_keeps_its_counts(recorded):
    async def job(ctx):
        log_outcome("x.done", IntakeOutcome(requests=3, found=5, stored=2))

    [row] = await recorded(job)
    assert (row.status, row.reason) == ("succeeded", None)
    assert row.counts == {"requests": 3, "failed": 0, "found": 5, "stored": 2}
    assert row.finished_at is not None


@pytest.mark.parametrize(
    ("outcome", "noted", "status", "reason"),
    [
        (IntakeOutcome(requests=1, failed=1), ["http_403"], "failed", "http_403"),
        (IntakeOutcome(requests=3, failed=1, found=4), ["read_timeout"], "partial", "read_timeout"),
        # It answered 200 and the parser refused it: no request failed.
        (IntakeOutcome(requests=1, failed=1), [], "failed", "unreadable_answer"),
        (IntakeOutcome(requests=2, found=1, quota_exhausted=True), [], "partial", "quota_used_up"),
    ],
)
async def test_an_incomplete_run_says_why(recorded, outcome, noted, status, reason):
    async def job(ctx):
        for code in noted:
            intake_log.note_failure(code)
        log_outcome("x.done", outcome)

    [row] = await recorded(job)
    assert (row.status, row.reason) == (status, reason)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            FetchError(DiscoveryFailureReason.READ_TIMEOUT, "secret https://x.example"),
            "read_timeout",
        ),
        (RuntimeError("secret"), "RuntimeError"),
        (asyncio.CancelledError(), "stopped"),
    ],
)
async def test_a_crash_is_recorded_without_its_message_and_still_raised(
    recorded, db_session, error, reason
):
    async def job(ctx):
        raise error

    with pytest.raises(type(error)):
        await recorded(job)
    row = await db_session.scalar(select(IntakeRun).where(IntakeRun.source == "testzz"))
    assert (row.status, row.reason) == ("failed", reason)


async def test_nothing_is_written_when_off_or_not_recording(recorded, monkeypatch):
    ran = []

    async def job(ctx):
        ran.append(1)
        intake_log.report(found=1)

    assert await recorded(job, ctx={}) == []
    monkeypatch.setattr(settings, "hn_intake_enabled", False)
    assert await recorded(job) == []
    assert len(ran) == 2


async def test_a_broken_recorder_never_stops_the_intake(monkeypatch):
    def broken():
        raise ConnectionError

    monkeypatch.setattr(intake_runs, "async_session_factory", broken)
    monkeypatch.setattr(settings, "hn_intake_enabled", True)
    ran = []

    async def job(ctx):
        ran.append(1)

    tracked = intake_runs.tracked("t", label="T", group="G", flag="hn_intake_enabled")(job)
    await tracked({intake_runs.RECORD: True})
    assert ran == [1]


async def test_every_cron_that_reads_a_source_is_tracked_once():
    keys = []
    for job in WorkerSettings.cron_jobs:
        name = job.name.removeprefix("cron:")
        source = intake_runs.source_of(job)
        assert (source is None) == (name.startswith("recover_") or name in NOT_SOURCES), name
        if source is not None:
            assert source.flag in type(settings).model_fields
            keys.append(source.key)
    assert len(keys) == len(set(keys)) > 40


async def test_every_provider_outcome_has_a_run_status():
    assert set(intake_runs.REPORTED) == set(ProviderOutcome)


async def test_every_stored_code_has_plain_words():
    for code in (*SignalFailureCode, *DiscoveryFailureReason):
        text = reason_text(code.value)
        assert text.endswith(".") and "_" not in text
    assert "403" in reason_text("http_403")
    assert "KeyError" in reason_text("KeyError")


async def test_schedules_in_words():
    every = {
        intake_runs.source_of(job).key: schedule_text(job)
        for job in WorkerSettings.cron_jobs
        if intake_runs.source_of(job)
    }
    assert every["hn_hiring"] == "Every 3 hours"
    assert every["funding_index"] == "Every 30 minutes"
    assert every["bluesky"] == "Every 15 minutes"
    assert every["workinluxembourg_jobs"] == "Every hour"
    assert every["portfolios"] == "Daily"
    assert every["sec_edgar"] == "Weekly"
    assert every["ireland_cro"] == "Monthly"


async def test_the_source_list_counts_runs_and_gives_the_last_reason(db_session, monkeypatch):
    def run(hours: float, status: str, reason: str | None = None) -> IntakeRun:
        at = NOW - timedelta(hours=hours)
        finished = None if status == "running" else at
        return IntakeRun(
            source="hn_hiring", status=status, reason=reason, started_at=at, finished_at=finished
        )

    db_session.add_all(
        [
            run(24 * 20, "failed", "timeout"),
            run(9, "succeeded"),
            run(6, "failed", "rate_limited"),
            # Its worker died: it has been "running" for too long.
            run(3, "running"),
        ]
    )
    await db_session.flush()
    monkeypatch.setattr(settings, "yc_intake_enabled", True)
    rows = {r["key"]: r for r in await every_source(db_session, WEEK_AGO, {"hn_hiring": True})}
    hn = rows["hn_hiring"]
    assert [hn[k] for k in ("runs", "succeeded", "failed", "state")] == [3, 1, 2, "on"]
    assert (hn["last_status"], hn["last_reason"]) == ("failed", "stopped")
    assert hn["last_reason_text"] == reason_text("stopped")
    assert {r["code"] for r in hn["reasons"]} == {"rate_limited", "stopped"}
    assert hn["last_success_at"] == NOW - timedelta(hours=9)
    # On in this API, but this worker never schedules it.
    assert (rows["yc"]["state"], rows["yc"]["runs"]) == ("not_scheduled", 0)
    assert rows["sbir"]["state"] == "off"


async def test_a_failed_run_is_explained_by_its_sources(db_session):
    from app.db import signal_ingest
    from app.models.signal_run import SignalRun

    domain = "whyzz.example"
    lease = await leased_run(db_session, domain)
    await signal_ingest.apply_signal_batch(
        db_session,
        lease=lease,
        batch=batch(domain, outcome=ProviderOutcome.FAILED, failure_code=SignalFailureCode.TIMEOUT),
        release_lease=True,
    )
    other = await new_run(db_session, "finezz.example")
    run = await db_session.get(SignalRun, lease.run_id)
    run.status, run.error_code, run.error_message = "failed", "collection_failed", "No."
    run.completed_at = NOW
    await db_session.flush()
    assert other != lease.run_id
    [why] = await queries.run_reasons(db_session, "signal_runs", WEEK_AGO)
    assert (why["provider"], why["code"], why["n"]) == ("first_party", "timeout", 1)
    assert why["companies"] == [domain]
    assert await queries.run_reasons(db_session, "customer_searches", WEEK_AGO) == []
