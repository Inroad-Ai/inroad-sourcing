"""The Hacker News intake cron (app/jobs/hn_intake.py): the flag is read on
every run, a failure never escapes the job, and the worker schedules it as
one run at a time. No intake really runs here."""

from __future__ import annotations

import logging

from app.core.settings import settings
from app.jobs import hn_intake as job
from app.jobs.worker import WorkerSettings


class FakeIntake:
    def __init__(self, error: Exception | None = None) -> None:
        self.runs = 0
        self.error = error

    async def run(self) -> None:
        self.runs += 1
        if self.error is not None:
            raise self.error


async def test_a_disabled_intake_does_nothing(monkeypatch):
    intake = FakeIntake()
    monkeypatch.setattr(settings, "hn_intake_enabled", False)
    monkeypatch.setattr(job, "build_intake", lambda: intake)
    await job.intake_hn_hiring({})
    assert intake.runs == 0


async def test_an_enabled_intake_runs_once(monkeypatch):
    intake = FakeIntake()
    monkeypatch.setattr(settings, "hn_intake_enabled", True)
    monkeypatch.setattr(job, "build_intake", lambda: intake)
    await job.intake_hn_hiring({})
    assert intake.runs == 1


async def test_a_failing_run_is_logged_without_its_message(monkeypatch, caplog):
    intake = FakeIntake(RuntimeError("secret https://acme.com/token=abc"))
    monkeypatch.setattr(settings, "hn_intake_enabled", True)
    monkeypatch.setattr(job, "build_intake", lambda: intake)
    with caplog.at_level(logging.ERROR, logger="app.jobs.hn_intake"):
        await job.intake_hn_hiring({})
    (record,) = [r for r in caplog.records if r.getMessage() == "signals.hn.intake_failed"]
    assert "secret" not in str(record.__dict__)


def test_the_flag_defaults_off():
    assert type(settings).model_fields["hn_intake_enabled"].default is False


def test_the_worker_runs_it_every_three_hours_one_at_a_time():
    (cron,) = [
        c
        for c in WorkerSettings.cron_jobs
        if getattr(c.coroutine, "scheduled_original", c.coroutine) is job.intake_hn_hiring
    ]
    assert cron.hour == {0, 3, 6, 9, 12, 15, 18, 21} and cron.minute == job.CRON_MINUTE
    assert (cron.unique, cron.job_id, cron.run_at_startup) == (True, None, False)
    assert cron.timeout_s == job.JOB_TIMEOUT_SECONDS
    # The run must end long before the next one is due.
    assert job.JOB_TIMEOUT_SECONDS < job.INTERVAL_HOURS * 3600 / 4


def test_the_local_worker_schedules_the_same_cron():
    from scripts.run_dev_worker import build_worker

    worker = build_worker(mock_olostep=True)
    (local,) = [
        c
        for c in worker.cron_jobs
        if getattr(c.coroutine, "scheduled_original", c.coroutine) is job.intake_hn_hiring
    ]
    production = job.cron_job()
    assert (local.hour, local.minute, local.job_id, local.unique, local.timeout_s) == (
        production.hour,
        production.minute,
        production.job_id,
        production.unique,
        production.timeout_s,
    )
