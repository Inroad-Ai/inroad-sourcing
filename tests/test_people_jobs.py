"""The people arq job, recovery sweep and dispatcher on real
Postgres with scripted sites. No live network.

Disabled flags and an absent keyring fail the run before any provider is
built; the job is a thin call into CompanyPeopleService, so claims, fenced
leases, attestation, suppression and attempt limits stay authoritative;
cancellation and worker death leave the run for the sweep, which re-offers
only existing runs and does nothing while collection is disabled."""

from __future__ import annotations

import asyncio
import inspect
import logging

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import app.jobs.collect_company_people as job
from app.core.service_auth import ServiceCaller, ServiceScope
from app.core.settings import settings
from app.db import people_lease as lease_db
from app.db import people_run as run_db
from app.db.people_privacy import ErasureIdentifier
from app.domain.people import PeopleProvider
from app.jobs.worker import WorkerSettings
from app.services.company_people import CompanyPeopleService
from app.services.first_party_people import FirstPartyPeopleProvider
from app.services.people_dispatch import JOB_NAME, dispatch_people_run
from tests.people_db_helpers import PeopleHarness
from tests.people_helpers import TEST_KEY_V1, TEST_KEY_V2, TEST_KEY_V3, b64
from tests.test_people_orchestration import (
    GatedTransport,
    _worker_died,
    new_run,
    run_row,
    site_for,
    suppress,
)

KEYS = f"1:verify:{b64(TEST_KEY_V1)},2:active:{b64(TEST_KEY_V2)}"
CALLER = ServiceCaller("inroad-api", ServiceScope.PEOPLE_COLLECT)


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


@pytest.fixture
def wired(people, monkeypatch):
    """Point the job at the test database; record every service it builds."""
    built: list[object] = []
    sites: dict[str, object] = {}

    def sessions():
        return AsyncSession(people.engine, expire_on_commit=False)

    def service(keyring):
        transport = sites.get("transport")
        built.append(transport)
        return CompanyPeopleService(
            session_factory=sessions,
            keyring=keyring,
            provider=FirstPartyPeopleProvider(transport=transport) if transport else None,
        )

    monkeypatch.setattr(job, "_sessions", sessions)
    monkeypatch.setattr(job, "_service", service)
    return built, sites


@pytest.fixture
def flags(monkeypatch):
    def set_flags(collection=True, provider=True, keys: str | None = KEYS):
        monkeypatch.setattr(settings, "people_collection_enabled", collection)
        monkeypatch.setattr(settings, "people_provider_first_party_enabled", provider)
        monkeypatch.setattr(settings, "people_read_enabled", False)
        monkeypatch.setattr(
            settings, "people_suppression_keys", SecretStr(keys) if keys is not None else None
        )

    set_flags(collection=False, provider=False, keys=None)
    return set_flags


class Redis:
    def __init__(self) -> None:
        self.jobs: list[tuple] = []

    async def enqueue_job(self, *args, **kwargs):
        self.jobs.append((args, kwargs))
        return object()


# --- disabled ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("collection", "provider", "expected"),
    [
        (False, False, "collection_disabled"),
        (False, True, "collection_disabled"),
        (True, False, "no_providers_enabled"),
    ],
)
async def test_a_disabled_job_fails_its_run_before_building_anything(
    people, wired, flags, collection, provider, expected
):
    built, sites = wired
    flags(collection=collection, provider=provider)
    domain = people.domain()
    site = site_for(domain)
    sites["transport"] = site.transport()
    run_id = await new_run(people, domain)
    await job.collect_company_people({}, str(run_id))
    assert built == [] and site.hits == []
    assert await run_row(people, run_id) == ("failed", None, expected, 1)
    # A redelivery finds a finished run and changes nothing.
    await job.collect_company_people({}, str(run_id))
    assert await run_row(people, run_id) == ("failed", None, expected, 1)


async def test_flags_are_read_when_the_job_runs_not_when_it_was_queued(people, wired, flags):
    built, sites = wired
    flags()  # enabled at dispatch time
    domain = people.domain()
    queue: list[tuple] = []

    async def enqueue(*args):
        queue.append(args)

    async with people.session() as db:
        run, created = await dispatch_people_run(
            db, caller=CALLER, domain=domain, request_id="r1", enqueue=enqueue, max_live_runs=1000
        )
    assert created and queue == [(JOB_NAME, str(run.id), f"people-run:{run.id}")]
    flags(collection=False)  # turned off before the worker picks it up
    sites["transport"] = site_for(domain).transport()
    await job.collect_company_people({}, queue[0][1])
    assert built == []
    assert (await run_row(people, run.id))[2] == "collection_disabled"


async def test_an_absent_keyring_fails_the_run_as_suppression_unavailable(
    people, wired, flags, caplog
):
    built, sites = wired
    flags(keys=None)
    domain = people.domain()
    run_id = await new_run(people, domain)
    await job.collect_company_people({}, str(run_id))
    assert built == []
    assert await run_row(people, run_id) == ("failed", None, "suppression_unavailable", 1)


async def test_a_keyring_missing_a_ledger_version_collects_nothing(people, wired, flags):
    built, sites = wired
    domain = people.domain()
    await suppress(people, ErasureIdentifier.email(f"someone@{people.domain()}"))  # a v2 row
    flags(keys=f"3:active:{b64(TEST_KEY_V3)}")
    site = site_for(domain)
    sites["transport"] = site.transport()
    run_id = await new_run(people, domain)
    await job.collect_company_people({}, str(run_id))
    assert site.hits == []
    assert await run_row(people, run_id) == ("failed", None, "suppression_unavailable", 1)


@pytest.mark.parametrize("bad", ["not-a-uuid", "", "1; DROP TABLE x"])
async def test_a_bad_run_id_is_ignored(wired, flags, bad, caplog):
    flags()
    await job.collect_company_people({}, bad)
    assert bad not in caplog.text or bad == ""


# --- enabled -----------------------------------------------------------------------


async def test_an_enabled_job_collects_through_the_service(people, wired, flags, caplog):
    caplog.set_level(logging.DEBUG)
    built, sites = wired
    flags()
    domain = people.domain()
    site = site_for(domain)
    sites["transport"] = site.transport()
    run_id = await new_run(people, domain)
    await job.collect_company_people({}, str(run_id))
    assert await run_row(people, run_id) == ("completed", "ok", None, 1)
    assert (await people.counts(domain))["persons"] == 7
    await job.collect_company_people({}, str(run_id))  # duplicate delivery
    assert await run_row(people, run_id) == ("completed", "ok", None, 1)
    logs = " ".join(
        f"{r.getMessage()} {getattr(r, 'extra_fields', '')}"
        for r in caplog.records
        if r.name.startswith("app.")  # httpx itself is silenced and redacted (P10)
    )
    for value in ("Jane", "Doe", f"jane@{domain}", "/team"):
        assert value not in logs


async def test_a_domain_suppressed_after_dispatch_gets_no_request(people, wired, flags):
    """Erasure racing dispatch: the opt-out lands between the API accepting
    the run and the worker starting it."""
    built, sites = wired
    flags()
    domain = people.domain()
    site = site_for(domain)
    sites["transport"] = site.transport()
    run_id = await new_run(people, domain)
    await suppress(people, ErasureIdentifier.domain(domain))
    await job.collect_company_people({}, str(run_id))
    assert site.hits == []
    assert await run_row(people, run_id) == ("failed", None, "domain_suppressed", 1)


async def test_a_person_erased_while_the_job_collects_is_not_written(people, wired, flags):
    built, sites = wired
    flags()
    domain = people.domain()
    gated = GatedTransport(site_for(domain).transport(), f"https://{domain}/team")
    sites["transport"] = gated
    run_id = await new_run(people, domain)
    task = asyncio.create_task(job.collect_company_people({}, str(run_id)))
    await gated.entered.wait()
    await suppress(people, ErasureIdentifier.person(domain, "Jane Doe"))
    gated.release.set()
    await task
    assert (await run_row(people, run_id))[0] == "completed"
    names = [
        row[0]
        for row in await people.rows(
            "SELECT display_name FROM sourcing.persons WHERE domain = :d", d=domain
        )
    ]
    assert "Jane Doe" not in names and len(names) == 6


async def test_a_live_lease_elsewhere_means_no_collection(people, wired, flags):
    built, sites = wired
    flags()
    domain = people.domain()
    await people.lease(domain)  # another run holds the (domain, provider) lease
    site = site_for(domain)
    sites["transport"] = site.transport()
    run_id = await new_run(people, domain)
    await job.collect_company_people({}, str(run_id))
    assert site.hits == []
    status, collection, error, _ = await run_row(people, run_id)
    assert (status, error) == ("failed", "collection_in_progress")


async def test_cancellation_leaves_the_run_for_the_sweep_which_finishes_it(people, wired, flags):
    built, sites = wired
    flags()
    domain = people.domain()
    gated = GatedTransport(site_for(domain).transport(), f"https://{domain}/team")
    sites["transport"] = gated
    run_id = await new_run(people, domain)
    task = asyncio.create_task(job.collect_company_people({}, str(run_id)))
    await gated.entered.wait()
    task.cancel()  # arq's timeout or a worker shutdown
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await people.counts(domain))["persons"] == 0
    assert (await run_row(people, run_id))[0] == "running"

    redis = Redis()
    await job.recover_people_runs({"redis": redis})
    assert str(run_id) not in [j[0][1] for j in redis.jobs]  # claim still live
    await _worker_died(people, domain)
    await job.recover_people_runs({"redis": redis})
    mine = [j for j in redis.jobs if j[0][1] == str(run_id)]
    assert len(mine) == 1
    (name, payload), kwargs = mine[0]
    assert name == JOB_NAME and payload == str(run_id)
    assert kwargs["_job_id"].startswith(f"people-recover:{run_id}:")

    sites["transport"] = site_for(domain).transport()
    await job.collect_company_people({}, payload)
    assert await run_row(people, run_id) == ("completed", "ok", None, 2)


async def test_attempts_are_bounded_by_the_claim_not_by_arq(people, wired, flags):
    built, sites = wired
    flags()
    domain = people.domain()
    run_id = await new_run(people, domain)
    for _ in range(3):  # three workers die mid-run
        async with people.session() as db:
            assert await run_db.claim_run(db, run_id=run_id, ttl=job.CLAIM_TTL) is not None
            await db.commit()
        await _worker_died(people, domain)
    await job.recover_people_runs({"redis": Redis()})
    assert await run_row(people, run_id) == ("failed", None, "run_abandoned", 3)
    sites["transport"] = site_for(domain).transport()
    await job.collect_company_people({}, str(run_id))
    assert await run_row(people, run_id) == ("failed", None, "run_abandoned", 3)
    assert built  # the service was built but its claim refused the run


async def test_a_stale_lease_from_a_dead_worker_is_taken_over(people, wired, flags):
    built, sites = wired
    flags()
    domain = people.domain()
    stale = await people.lease(domain)
    await _worker_died(people, domain)
    sites["transport"] = site_for(domain).transport()
    run_id = await new_run(people, domain)
    await job.collect_company_people({}, str(run_id))
    assert await run_row(people, run_id) == ("completed", "ok", None, 1)
    # The dead worker's lease epoch can no longer write.
    async with people.session() as db:
        with pytest.raises(lease_db.PeopleLeaseLostError):
            await lease_db.lock_fenced_state(db, stale)


# --- the sweep ---------------------------------------------------------------------


@pytest.mark.parametrize(("collection", "provider"), [(False, False), (False, True), (True, False)])
async def test_the_sweep_does_nothing_while_disabled(
    people, monkeypatch, flags, collection, provider
):
    flags(collection=collection, provider=provider)

    def explode(*args, **kwargs):
        raise AssertionError("the sweep must not touch anything while disabled")

    monkeypatch.setattr(job, "_service", explode)
    monkeypatch.setattr(job, "_sessions", explode)
    redis = Redis()
    await job.recover_people_runs({"redis": redis})
    assert redis.jobs == []


async def test_the_sweep_needs_the_keyring(people, monkeypatch, flags):
    flags(keys=None)
    monkeypatch.setattr(job, "_service", lambda *a: (_ for _ in ()).throw(AssertionError()))
    redis = Redis()
    await job.recover_people_runs({"redis": redis})
    assert redis.jobs == []


async def test_the_sweep_reoffers_a_lost_dispatch_but_never_creates_a_run(people, wired, flags):
    flags()
    domain = people.domain()
    run_id = await new_run(people, domain)
    await people.backdate(
        "UPDATE sourcing.people_runs SET created_at = now() - interval '1 hour' WHERE id = :r",
        r=run_id,
    )
    before = int(await people.scalar("SELECT count(*) FROM sourcing.people_runs"))
    redis = Redis()
    await job.recover_people_runs({"redis": redis})
    assert str(run_id) in [j[0][1] for j in redis.jobs]
    assert all(j[0][0] == JOB_NAME and len(j[0]) == 2 for j in redis.jobs)
    assert int(await people.scalar("SELECT count(*) FROM sourcing.people_runs")) == before


# --- dispatcher ----------------------------------------------------------------------


async def test_concurrent_dispatch_of_one_request_creates_one_run(people, flags):
    domain = people.domain()
    queue: list[tuple] = []

    async def enqueue(*args):
        queue.append(args)

    async def dispatch():
        async with people.session() as db:
            return await dispatch_people_run(
                db,
                caller=CALLER,
                domain=domain,
                request_id="same",
                enqueue=enqueue,
                max_live_runs=1000,
            )

    results = await asyncio.gather(*(dispatch() for _ in range(5)))
    ids = {run.id for run, _ in results}
    assert len(ids) == 1 and sum(created for _, created in results) == 1
    assert len(queue) == 1


async def test_concurrent_dispatch_respects_the_live_run_cap(people, flags):
    await people.backdate(
        "UPDATE sourcing.people_runs SET status = 'failed', error_code = 'run_abandoned', "
        "error_message = 'x', completed_at = now() WHERE status IN ('pending', 'running')"
    )

    async def enqueue(*args):
        return None

    async def dispatch(i: int):
        async with people.session() as db:
            try:
                await dispatch_people_run(
                    db,
                    caller=CALLER,
                    domain=people.domain(),
                    request_id=f"cap-{i}",
                    enqueue=enqueue,
                    max_live_runs=2,
                )
                return True
            except Exception:
                return False

    results = await asyncio.gather(*(dispatch(i) for i in range(6)))
    assert sum(results) == 2


# --- registration ------------------------------------------------------------------


def test_the_worker_registers_the_job_without_arq_retries():
    people = [f for f in WorkerSettings.functions if getattr(f, "name", None) == JOB_NAME]
    assert len(people) == 1
    assert people[0].max_tries == 1
    assert people[0].timeout_s == job.JOB_TIMEOUT_SECONDS
    assert job.JOB_TIMEOUT_SECONDS > job.RUN_TIMEOUT_SECONDS + job.CANCELLATION_ALLOWANCE_SECONDS
    sweeps = [
        c
        for c in WorkerSettings.cron_jobs
        if getattr(c.coroutine, "scheduled_original", c.coroutine) is job.recover_people_runs
    ]
    assert len(sweeps) == 1 and sweeps[0].run_at_startup is False


def test_no_cron_creates_or_dispatches_a_new_run():
    for cron in WorkerSettings.cron_jobs:
        source = inspect.getsource(getattr(cron.coroutine, "scheduled_original", cron.coroutine))
        assert "dispatch_people_run" not in source and "create_or_get_existing" not in source


def test_the_job_does_not_reimplement_orchestration():
    source = inspect.getsource(job)
    for forbidden in ("apply_people_batch", "acquire_lease", "httpx", "SafeFetcher", "Retry("):
        assert forbidden not in source


def test_the_job_payload_is_a_run_id():
    params = list(inspect.signature(job.collect_company_people).parameters)
    assert params == ["ctx", "run_id"]
    assert PeopleProvider.FIRST_PARTY.value not in inspect.getsource(job.collect_company_people)
