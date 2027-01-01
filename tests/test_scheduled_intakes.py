"""Scheduled source views reuse database runs without leaking arbitrary metadata."""

from datetime import UTC, datetime, timedelta

import pytest

from app.admin_panel import scheduled
from app.jobs.scheduled import Schedule, ScheduledJob, ScheduledJobsOut
from app.models.intake_run import IntakeRun

pytestmark = pytest.mark.asyncio


async def test_intake_counts_daily_history_and_interrupted_runs_use_existing_rows(
    db_session, monkeypatch
):
    now = datetime.now(UTC)
    entry = ScheduledJob(
        key="cron:test_intake",
        function="test_intake",
        label="Test source",
        description="Read a public test source.",
        registered=True,
        enabled=True,
        tracking="intake",
        source_key="test_source",
        schedule=Schedule(minute=0),
        run_at_startup=False,
        timeout_seconds=60,
    )

    async def catalog(*args, **kwargs):
        return ScheduledJobsOut(
            service="inroad-sourcing",
            queue="test",
            checked_at=now,
            published_at=now,
            history_started_at=now,
            jobs=[entry],
        )

    monkeypatch.setattr(scheduled, "read", catalog)
    db_session.add_all(
        [
            IntakeRun(
                source="test_source",
                status="succeeded",
                counts={"stored": 5},
                started_at=now - timedelta(hours=2),
                finished_at=now - timedelta(hours=1),
            ),
            IntakeRun(
                source="test_source",
                status="partial",
                reason="person@example.com",
                counts={"stored": 2, "person@example.com": 4, "requests": True},
                started_at=now - timedelta(minutes=30),
                finished_at=now - timedelta(minutes=29),
            ),
            IntakeRun(
                source="test_source",
                status="running",
                counts={},
                started_at=now - timedelta(minutes=10),
            ),
            IntakeRun(
                source="other_source",
                status="failed",
                reason="private body",
                counts={},
                started_at=now - timedelta(minutes=1),
            ),
        ]
    )
    await db_session.flush()
    result = await scheduled.scheduled_jobs(db_session, object())
    job = result.jobs[0]
    assert job.history_available
    assert (job.counts_24h.succeeded, job.counts_24h.failed, job.counts_24h.interrupted) == (
        1,
        1,
        1,
    )
    assert job.last_run.status == "interrupted"
    assert job.last_run.finished_at and job.last_run.error_code == "worker_interrupted"
    assert job.last_success_at == now - timedelta(hours=1)
    assert job.history_started_at == now - timedelta(hours=2)
    assert job.daily_outcomes[-1].succeeded == 1
    assert job.recent_runs[1].counts == {"stored": 2}
    assert job.recent_runs[1].error_code == "job_failed"
    assert "person@example.com" not in result.model_dump_json()
    assert "private body" not in result.model_dump_json()


async def test_intake_recent_limit_is_per_source(db_session, monkeypatch):
    now = datetime.now(UTC)
    jobs = [
        ScheduledJob(
            key=f"cron:{source}",
            function=source,
            label=source,
            description="Read test data.",
            registered=True,
            enabled=True,
            tracking="intake",
            source_key=source,
            schedule=Schedule(minute=0),
            run_at_startup=False,
            timeout_seconds=60,
        )
        for source in ("source_a", "source_b")
    ]

    async def catalog(*args, **kwargs):
        return ScheduledJobsOut(service="inroad-sourcing", queue="test", checked_at=now, jobs=jobs)

    monkeypatch.setattr(scheduled, "read", catalog)
    for source in ("source_a", "source_b"):
        db_session.add_all(
            [
                IntakeRun(
                    source=source,
                    status="succeeded",
                    counts={},
                    started_at=now - timedelta(seconds=n + 1),
                    finished_at=now,
                )
                for n in range(55)
            ]
        )
    await db_session.flush()
    result = await scheduled.scheduled_jobs(db_session, object())
    assert [len(job.recent_runs) for job in result.jobs] == [50, 50]
    assert [job.counts_24h.succeeded for job in result.jobs] == [55, 55]
