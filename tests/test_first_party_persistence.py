"""The first-party provider's batches through real persistence: a collected
batch applies under a lease, the source registry round-trips and feeds the
next run, and a recent research run's stored discovery is reused only when
it is fresh and of the current schema version."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from app.db import admin_reads
from app.db import research_run as research_run_db
from app.db import signal_ingest as ingest_db
from app.db import signal_sources as sources_db
from app.db.discovery_result import to_dict
from app.db.signal_lease import LeaseLostError
from app.domain.budget import SignalBudget
from app.domain.signal_batch import SignalApplyStatus, SourceRegistryKind
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY
from app.domain.signals import SignalProvider
from app.domain.website_discovery import PageType
from app.models.signal_source import SignalSource
from app.services.first_party_signals import FirstPartyRequest, FirstPartySignalProvider
from tests.first_party_site import ROOT, discovery
from tests.signal_db_helpers import counts, expire_lease, leased, rows
from tests.test_first_party_provider import Clock, standard_site

FP = SignalProvider.FIRST_PARTY
DOMAIN = "acme.test"


async def _collect(site, request):
    async def no_discovery(domain):
        raise AssertionError("discovery should not run")

    provider = FirstPartySignalProvider(transport=site.transport(), discover=no_discovery)
    return await provider.collect(request, SignalBudget(DEFAULT_SIGNAL_POLICY, clock=Clock()))


async def test_a_collected_batch_persists_and_its_registry_drives_the_next_run(db_session):
    first = await _collect(
        standard_site(),
        FirstPartyRequest(
            domain=DOMAIN, stored_discovery=discovery((f"{ROOT}/blog", PageType.BLOG))
        ),
    )
    lease = await leased(db_session, DOMAIN)
    report = await ingest_db.apply_signal_batch(
        db_session, lease=lease, batch=first, release_lease=True
    )
    assert report.status is SignalApplyStatus.APPLIED
    assert (report.signals_created, report.sources_registered) == (2, 2)
    totals = await counts(db_session, DOMAIN)
    assert (totals["signals"], totals["evidence"], totals["items"]) == (2, 3, 3)

    registered = await sources_db.load_sources(db_session, domain=DOMAIN, provider=FP)
    assert [(s.normalized_url, s.kind) for s in registered] == [
        (f"{ROOT}/feed.xml", SourceRegistryKind.FEED),
        (f"{ROOT}/blog", SourceRegistryKind.INDEX_PAGE),
    ]

    site = standard_site()
    second = await _collect(site, FirstPartyRequest(domain=DOMAIN, registered=tuple(registered)))
    assert site.hits.count(f"{ROOT}/") == 1  # identity confirmed once; no discovery ran
    lease = await leased(db_session, DOMAIN)
    again = await ingest_db.apply_signal_batch(db_session, lease=lease, batch=second)
    assert (again.signals_created, again.signals_reobserved) == (0, 2)


async def test_a_failing_source_streak_is_recorded_and_reset(db_session):
    def run_with(feed_ok: bool):
        site = standard_site()
        if not feed_ok:
            site.status(f"{ROOT}/feed.xml", 500)
        return _collect(
            site,
            FirstPartyRequest(
                domain=DOMAIN, stored_discovery=discovery((f"{ROOT}/blog", PageType.BLOG))
            ),
        )

    for feed_ok in (False, False, True, False):
        batch = await run_with(feed_ok)
        lease = await leased(db_session, DOMAIN)
        await ingest_db.apply_signal_batch(db_session, lease=lease, batch=batch, release_lease=True)
    (feed,) = await rows(
        db_session,
        "SELECT consecutive_failures, last_fetch_outcome FROM sourcing.signal_sources "
        "WHERE domain = :d AND kind = 'feed'",
        d=DOMAIN,
    )
    assert (feed.consecutive_failures, feed.last_fetch_outcome) == (1, "provider_unavailable")


async def test_paused_source_is_excluded_from_the_next_collection(db_session):
    batch = await _collect(
        standard_site(),
        FirstPartyRequest(
            domain=DOMAIN, stored_discovery=discovery((f"{ROOT}/blog", PageType.BLOG))
        ),
    )
    lease = await leased(db_session, DOMAIN)
    await ingest_db.apply_signal_batch(db_session, lease=lease, batch=batch, release_lease=True)
    source = await db_session.scalar(
        select(SignalSource).where(SignalSource.domain == DOMAIN, SignalSource.kind == "feed")
    )
    assert source is not None
    await admin_reads.set_source_paused(db_session, source=source, paused=True)

    registered = await sources_db.load_sources(db_session, domain=DOMAIN, provider=FP)
    assert all(item.kind is not SourceRegistryKind.FEED for item in registered)


async def _research_run(db, *, payload, age: timedelta):
    run, _ = await research_run_db.create_or_get_existing(
        db, caller_service="inroad-api", request_id=f"stored-{age}-{id(payload)}", domain=DOMAIN
    )
    await db.execute(
        text(
            "UPDATE sourcing.research_runs SET status = 'completed', discovery_result = "
            "CAST(:p AS jsonb), completed_at = clock_timestamp() - make_interval(secs => :age) "
            "WHERE id = :id"
        ),
        {"p": json.dumps(payload), "age": age.total_seconds(), "id": run.id},
    )


async def test_a_recent_stored_discovery_is_reused(db_session):
    await _research_run(
        db_session,
        payload=to_dict(discovery((f"{ROOT}/blog", PageType.BLOG))),
        age=timedelta(days=1),
    )
    found = await sources_db.reusable_discovery(
        db_session, domain=DOMAIN, max_age=timedelta(days=7)
    )
    assert found is not None and found.root_url == ROOT


async def test_a_stale_or_foreign_stored_discovery_is_not_reused(db_session):
    stale = to_dict(discovery((f"{ROOT}/blog", PageType.BLOG)))
    await _research_run(db_session, payload=stale, age=timedelta(days=30))
    assert (
        await sources_db.reusable_discovery(db_session, domain=DOMAIN, max_age=timedelta(days=7))
        is None
    )

    future_version = {**stale, "schema_version": 99}
    await _research_run(db_session, payload=future_version, age=timedelta(hours=1))
    assert (
        await sources_db.reusable_discovery(db_session, domain=DOMAIN, max_age=timedelta(days=7))
        is None
    )

    await _research_run(db_session, payload={"schema_version": 1}, age=timedelta(minutes=5))
    assert (
        await sources_db.reusable_discovery(db_session, domain=DOMAIN, max_age=timedelta(days=7))
        is None
    )


async def test_a_fenced_out_worker_cannot_write_the_registry(db_session):
    batch = await _collect(
        standard_site(),
        FirstPartyRequest(
            domain=DOMAIN, stored_discovery=discovery((f"{ROOT}/blog", PageType.BLOG))
        ),
    )
    stale = await leased(db_session, DOMAIN)
    await expire_lease(db_session, DOMAIN)
    await leased(db_session, DOMAIN)
    with pytest.raises(LeaseLostError):
        await ingest_db.apply_signal_batch(db_session, lease=stale, batch=batch)
    assert await sources_db.load_sources(db_session, domain=DOMAIN, provider=FP) == []


async def test_a_late_older_fetch_result_never_overwrites_a_newer_one(db_session):
    from app.domain.signal_batch import SignalBatch, SourceFoundVia, SourceRegistration
    from app.domain.signal_outcomes import ProviderOutcome
    from app.domain.signals import SignalFailureCode
    from tests.signal_db_helpers import ago

    def registration(hours: float, outcome: SignalFailureCode | None):
        return SignalBatch(
            domain=DOMAIN,
            provider=FP,
            outcome=ProviderOutcome.SUCCEEDED,
            started_at=ago(hours),
            sources=(
                SourceRegistration(
                    normalized_url=f"{ROOT}/feed.xml",
                    kind=SourceRegistryKind.FEED,
                    site=DOMAIN,
                    found_via=SourceFoundVia.FEED_AUTODISCOVERY,
                    observed_at=ago(hours),
                    fetched=True,
                    fetch_outcome=outcome,
                ),
            ),
        )

    for batch in (registration(1, None), registration(5, SignalFailureCode.TIMEOUT)):
        lease = await leased(db_session, DOMAIN)
        await ingest_db.apply_signal_batch(db_session, lease=lease, batch=batch, release_lease=True)
    (feed,) = await rows(
        db_session,
        "SELECT consecutive_failures, last_fetch_outcome FROM sourcing.signal_sources "
        "WHERE domain = :d",
        d=DOMAIN,
    )
    assert (feed.consecutive_failures, feed.last_fetch_outcome) == (0, "ok")
