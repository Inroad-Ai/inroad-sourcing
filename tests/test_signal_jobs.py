"""The collect_company_signals arq job and the recovery sweep, on the real
test database: the disabled flag, duplicate and concurrent delivery, crash
recovery, exhausted attempts, a claim lost mid-run, timeouts and errors.
The collection service is replaced where a test needs to control timing or
failure; where it is real, every provider is disabled (no network)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.settings import settings
from app.db import signal_run as run_db
from app.domain.signal_outcomes import CollectionStatus, CollectionVerdict
from app.jobs import collect_company_signals as job
from app.services.company_signals import SignalRunOutcome
from tests.signal_db_helpers import fresh_domain, purge, rows


@pytest.fixture
async def env(test_database_url, monkeypatch):
    engine = create_async_engine(test_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(job, "async_session_factory", factory)
    domains: list[str] = []
    try:
        yield engine, factory, domains
    finally:
        async with engine.connect() as connection:
            for domain in domains:
                await purge(connection, domain)
            await connection.commit()
        await engine.dispose()


def enable(monkeypatch, *, collection=True, first_party=True, gdelt=False):
    monkeypatch.setattr(settings, "signal_collection_enabled", collection)
    monkeypatch.setattr(settings, "signal_provider_first_party_enabled", first_party)
    monkeypatch.setattr(settings, "signal_provider_gdelt_enabled", gdelt)


async def new_run(factory, domains) -> uuid.UUID:
    domain = fresh_domain()
    domains.append(domain)
    async with factory() as db:
        run, _ = await run_db.create_or_get_existing(
            db, request_id=f"job-{uuid.uuid4().hex}", domain=domain
        )
        await db.commit()
    return run.id


async def state(engine, run_id) -> tuple:
    async with engine.connect() as connection:
        (row,) = await rows(
            connection,
            "SELECT status, attempt, collection_status, error_code, summary "
            "FROM sourcing.signal_runs WHERE id = :i",
            i=run_id,
        )
    return tuple(row)


class FakeService:
    """Stands in for CompanySignalService. `calls` counts collections."""

    calls = 0
    delay = 0.0
    error: Exception | None = None

    def __init__(self, **kwargs) -> None:
        type(self).constructed = True

    async def collect(self, claim):
        type(self).calls += 1
        try:
            await asyncio.sleep(type(self).delay)
        except asyncio.CancelledError:
            type(self).cancelled = True
            raise
        if type(self).error:
            raise type(self).error
        return SignalRunOutcome(
            verdict=CollectionVerdict(CollectionStatus.OK),
            reports=[],
            summary={
                "schema_version": 1,
                "collection_status": "ok",
                "requests_made": 0,
                "providers": [],
            },
        )


@pytest.fixture
def fake(monkeypatch):
    class Fake(FakeService):
        calls = 0
        delay = 0.0
        error = None
        constructed = False
        cancelled = False

    monkeypatch.setattr(job, "CompanySignalService", Fake)
    return Fake


# --- flags ------------------------------------------------------------------------------------


async def test_a_queued_job_does_nothing_once_collection_is_disabled(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch, collection=False)
    run_id = await new_run(factory, domains)
    await job.collect_company_signals({"redis": None}, str(run_id))
    status, attempt, collection_status, error_code, _ = await state(engine, run_id)
    assert (status, error_code, collection_status) == ("failed", "collection_disabled", None)
    assert fake.constructed is False and fake.calls == 0


async def test_every_provider_off_fails_the_run_without_touching_the_network(env, monkeypatch):
    engine, factory, domains = env
    enable(monkeypatch, collection=True, first_party=False, gdelt=False)
    run_id = await new_run(factory, domains)
    await job.collect_company_signals({"redis": None}, str(run_id))
    status, _, collection_status, error_code, summary = await state(engine, run_id)
    assert (status, collection_status, error_code) == ("failed", "failed", "no_providers_enabled")
    assert {p["outcome"] for p in summary["providers"]} == {"disabled"}


# --- delivery -----------------------------------------------------------------------------------


async def test_a_run_completes_with_its_verdict_and_summary(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch)
    run_id = await new_run(factory, domains)
    await job.collect_company_signals({"redis": None}, str(run_id))
    status, attempt, collection_status, error_code, summary = await state(engine, run_id)
    assert (status, attempt, collection_status, error_code) == ("completed", 1, "ok", None)
    assert summary["collection_status"] == "ok"


async def test_a_duplicate_delivery_after_completion_is_a_no_op(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch)
    run_id = await new_run(factory, domains)
    await job.collect_company_signals({"redis": None}, str(run_id))
    await job.collect_company_signals({"redis": None}, str(run_id))
    assert fake.calls == 1
    assert (await state(engine, run_id))[:2] == ("completed", 1)


async def test_concurrent_deliveries_collect_exactly_once(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch)
    fake.delay = 0.3
    run_id = await new_run(factory, domains)
    await asyncio.gather(
        *(job.collect_company_signals({"redis": None}, str(run_id)) for _ in range(6))
    )
    assert fake.calls == 1
    assert (await state(engine, run_id))[:2] == ("completed", 1)


async def test_an_invalid_run_id_is_ignored(env, monkeypatch, fake):
    enable(monkeypatch)
    await job.collect_company_signals({"redis": None}, "not-a-uuid")
    assert fake.calls == 0


# --- crashes and recovery -------------------------------------------------------------------------


async def _expire_claim(engine, run_id) -> None:
    async with engine.connect() as connection:
        await connection.execute(
            text(
                "UPDATE sourcing.signal_runs SET claim_expires_at = clock_timestamp() - "
                "interval '1 second' WHERE id = :i"
            ),
            {"i": run_id},
        )
        await connection.commit()


async def test_a_run_whose_worker_died_is_taken_over_and_finished(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch)
    run_id = await new_run(factory, domains)
    async with factory() as db:  # a worker claims it, then dies
        assert await run_db.claim_run(db, run_id=run_id, ttl=timedelta(minutes=10)) is not None
        await db.commit()
    await job.collect_company_signals({"redis": None}, str(run_id))
    assert fake.calls == 0  # its claim is still live: hands off
    await _expire_claim(engine, run_id)
    await job.collect_company_signals({"redis": None}, str(run_id))
    assert fake.calls == 1
    assert (await state(engine, run_id))[:2] == ("completed", 2)


async def test_exhausted_attempts_are_abandoned_by_the_sweep_not_retried(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch)
    run_id = await new_run(factory, domains)
    for _ in range(job.MAX_ATTEMPTS):
        async with factory() as db:
            assert await run_db.claim_run(db, run_id=run_id, ttl=timedelta(minutes=10)) is not None
            await db.commit()
        await _expire_claim(engine, run_id)
    await job.collect_company_signals({"redis": None}, str(run_id))
    assert fake.calls == 0

    class Redis:
        async def enqueue_job(self, name, enqueued_run_id, _job_id):
            # The sweep is global: other tests' stale runs may be enqueued too.
            assert enqueued_run_id != str(run_id), "an abandoned run is not re-enqueued"
            return object()

    await job.recover_signal_runs({"redis": Redis()})
    status, attempt, _, error_code, _ = await state(engine, run_id)
    assert (status, attempt, error_code) == ("failed", job.MAX_ATTEMPTS, "run_abandoned")


async def test_the_sweep_re_enqueues_lost_and_stalled_runs(env, monkeypatch):
    engine, factory, domains = env
    lost = await new_run(factory, domains)
    stalled = await new_run(factory, domains)
    fresh = await new_run(factory, domains)
    async with engine.connect() as connection:
        # The grace is 15 minutes: one run is well past it, one is inside it.
        for run_id, age in ((lost, timedelta(hours=1)), (fresh, timedelta(minutes=5))):
            await connection.execute(
                text(
                    "UPDATE sourcing.signal_runs "
                    "SET created_at = now() - CAST(:age AS interval) WHERE id = :i"
                ),
                {"i": run_id, "age": age},
            )
        await connection.commit()
    async with factory() as db:
        await run_db.claim_run(db, run_id=stalled, ttl=timedelta(minutes=10))
        await db.commit()
    await _expire_claim(engine, stalled)

    enqueued: list[tuple] = []

    class Redis:
        async def enqueue_job(self, name, run_id, _job_id):
            enqueued.append((name, run_id, _job_id))
            return object()

    await job.recover_signal_runs({"redis": Redis()})
    ours = {run_id for _, run_id, _ in enqueued} & {str(lost), str(stalled), str(fresh)}
    assert ours == {str(lost), str(stalled)}
    assert all(name == job.JOB_NAME for name, _, _ in enqueued)
    job_ids = {job_id.rsplit(":", 1)[0] for _, run_id, job_id in enqueued if run_id in ours}
    assert job_ids == {f"signal-recover:{lost}:0", f"signal-recover:{stalled}:1"}


async def test_a_kept_result_of_an_earlier_recovery_job_cannot_block_the_next_sweep(
    env, monkeypatch
):
    """arq keeps a finished job's result (an hour by default) and refuses to
    enqueue its id again; recovery ids change every sweep tick."""
    engine, factory, domains = env
    lost = await new_run(factory, domains)
    async with engine.connect() as connection:
        await connection.execute(
            text(
                "UPDATE sourcing.signal_runs SET created_at = now() - interval '1 hour' "
                "WHERE id = :i"
            ),
            {"i": lost},
        )
        await connection.commit()
    enqueued: list[str] = []

    class Redis:
        async def enqueue_job(self, name, run_id, _job_id):
            if run_id == str(lost):
                enqueued.append(_job_id)
            return None if _job_id in enqueued[:-1] else object()

    tick = {"now": 100}
    monkeypatch.setattr(job, "_sweep_tick", lambda: tick["now"])
    await job.recover_signal_runs({"redis": Redis()})
    tick["now"] = 101  # the next sweep, five minutes later
    await job.recover_signal_runs({"redis": Redis()})
    assert len(enqueued) == 2 and enqueued[0] != enqueued[1]


async def test_a_worker_that_loses_its_claim_stops_and_writes_no_verdict(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch)
    monkeypatch.setattr(job, "CLAIM_TTL", timedelta(seconds=1.5))  # heartbeat every 0.5 s
    fake.delay = 5.0
    run_id = await new_run(factory, domains)
    task = asyncio.create_task(job.collect_company_signals({"redis": None}, str(run_id)))
    await asyncio.sleep(0.2)
    await _expire_claim(engine, run_id)
    async with factory() as db:  # another worker takes over
        taken = await run_db.claim_run(db, run_id=run_id, ttl=timedelta(minutes=10))
        await db.commit()
    assert taken is not None and taken.attempt == 2
    # Wait without cancelling the job: the worker itself must stop its work.
    done, _ = await asyncio.wait({task}, timeout=3)
    assert task in done and task.exception() is None
    assert fake.cancelled
    status, attempt, collection_status, error_code, _ = await state(engine, run_id)
    assert (status, attempt, collection_status, error_code) == ("running", 2, None, None)


async def test_a_run_that_overruns_its_timeout_is_failed(env, monkeypatch, fake):
    engine, factory, domains = env
    enable(monkeypatch)
    monkeypatch.setattr(job, "RUN_TIMEOUT_SECONDS", 0.2)
    fake.delay = 5.0
    run_id = await new_run(factory, domains)
    await job.collect_company_signals({"redis": None}, str(run_id))
    assert (await state(engine, run_id))[0::3] == ("failed", "unexpected_error")


async def test_a_service_error_fails_the_run_generically(env, monkeypatch, fake, caplog):
    from app.core.logging import JsonFormatter

    caplog.set_level("INFO")
    engine, factory, domains = env
    enable(monkeypatch)
    fake.error = RuntimeError("secret detail https://example.com/x")
    run_id = await new_run(factory, domains)
    await job.collect_company_signals({"redis": None}, str(run_id))
    async with engine.connect() as connection:
        (row,) = await rows(
            connection,
            "SELECT status, error_code, error_message FROM sourcing.signal_runs WHERE id = :i",
            i=run_id,
        )
    assert (row.status, row.error_code) == ("failed", "unexpected_error")
    assert "secret" not in row.error_message and "example.com" not in row.error_message
    logged = [JsonFormatter().format(record) for record in caplog.records]
    assert any("signals.run_failed" in line and "RuntimeError" in line for line in logged)
    assert not any("secret" in line or "example.com" in line for line in logged)


# --- configuration guards ------------------------------------------------------------------------


def test_every_signal_flag_defaults_to_off_and_ats_is_untouched(monkeypatch):
    from pathlib import Path

    from app.core.settings import Settings

    for name in (
        "SIGNAL_COLLECTION_ENABLED",
        "SIGNAL_PROVIDER_FIRST_PARTY_ENABLED",
        "SIGNAL_PROVIDER_GDELT_ENABLED",
        "JOB_INGESTION_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.signal_collection_enabled is False
    assert defaults.signal_provider_first_party_enabled is False
    assert defaults.signal_provider_gdelt_enabled is False
    assert defaults.job_ingestion_enabled is False
    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    for line in (
        "SIGNAL_COLLECTION_ENABLED=false",
        "SIGNAL_PROVIDER_FIRST_PARTY_ENABLED=false",
        "SIGNAL_PROVIDER_GDELT_ENABLED=false",
        "JOB_INGESTION_ENABLED=false",
    ):
        assert line in example.splitlines()


def test_the_worker_registers_the_job_and_the_recovery_sweep():
    from app.jobs.worker import WorkerSettings

    names = {getattr(f, "name", None) or f.__name__ for f in WorkerSettings.functions}
    assert {"research_company", job.JOB_NAME} <= names
    # PR #8 adds its own (disabled-by-default) people sweep alongside, and
    # the Hacker News intake (off unless HN_INTAKE_ENABLED), then the job index
    # refresh (off unless JOB_INDEX_REFRESH_ENABLED) and description retention
    # (off unless JOB_DESCRIPTION_RETENTION_ENABLED), and the HN job stories
    # and funding index (off unless HN_JOB_INTAKE_ENABLED, FUNDING_INDEX_ENABLED),
    # then one intake per company register (each off unless its own *_INTAKE_ENABLED
    # or register flag).
    assert [c.coroutine.__name__ for c in WorkerSettings.cron_jobs] == [
        "recover_signal_runs",
        "recover_people_runs",
        "recover_research_runs",
        "recover_discovery_runs",
        "intake_hn_hiring",
        "intake_hn_jobs",
        "refresh_funding_index",
        "intake_portfolios",
        "refresh_job_index",
        "clear_stale_job_descriptions",
        "refresh_uk_sponsor_register",
        "sec_edgar_intake_job",
        "ireland_cro_intake_job",
        "singapore_acra_intake_job",
        "canada_corporations_intake_job",
        "bluesky_intake_job",
        "uk_companies_house_intake_job",
        "github_org_intake_job",
        "process_register_leads",
        "nl_ind_intake_job",
        "sbir_intake_job",
        "betalist_intake_job",
        "refresh_ats_boards",
        "yc_intake_job",
        # Free open-data intakes and lead enrichment (docs/free-data-crons.md),
        # each off unless its own flag is set.
        "gleif_lei_intake_job",
        "clinicaltrials_intake_job",
        "whoisds_domains_intake_job",
        "pypi_packages_intake_job",
        "npm_packages_intake_job",
        "norway_brreg_intake_job",
        "finland_prh_intake_job",
        "us_usaspending_intake_job",
        "fda_510k_intake_job",
        "eu_ted_intake_job",
        "itunes_apps_intake_job",
        "france_sirene_intake_job",
        "israel_companies_intake_job",
        "ats_board_list_intake_job",
        "innovate_uk_intake_job",
        "nih_reporter_intake_job",
        "wikidata_founders_intake_job",
        "ef_portfolio_intake_job",
        "remotive_jobs_intake_job",
        "remoteok_jobs_intake_job",
        "crates_io_intake_job",
        "rubygems_intake_job",
        "jobboard_deutschland_intake_job",
        "jobtech_se_intake_job",
        "weworkremotely_intake_job",
        "himalayas_intake_job",
        "jobicy_intake_job",
        "workingnomads_intake_job",
        "myjobmag_intake_job",
        "nodesk_intake_job",
        "landingjobs_intake_job",
        "eic_accelerator_intake_job",
        "czech_ares_intake_job",
        "estonia_ariregister_intake_job",
        "eu_cordis_intake_job",
        "whois_domain_age_job",
        "yc_founders_job",
        "rdap_domain_age_job",
        "hn_hiring_contacts_job",
        "workinluxembourg_jobs_job",
    ]
