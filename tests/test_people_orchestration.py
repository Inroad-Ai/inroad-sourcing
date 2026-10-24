"""People collection orchestration (DESIGN.md section 21) on real Postgres
with scripted sites: claims, fenced leases, takeover, cancellation,
recovery, suppression and erasure racing a collection, completeness and
absence semantics, and the privacy of what is persisted. No live network."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import app.services.company_people as orchestration
from app.db import people_run as run_db
from app.db.people_ingest import _listing_statuses
from app.db.people_privacy import ErasureIdentifier, erase, purge, register_erasure
from app.domain.people import ListingStatus
from app.domain.people_keys import name_key
from app.domain.people_outcomes import PeopleCollectionStatus as C
from app.domain.people_outcomes import PeoplePersistErrorCode, PeopleSkipReason
from app.domain.people_outcomes import PeopleProviderOutcome as O
from app.domain.people_outcomes import PeopleRunErrorCode as R
from app.domain.people_policy import DEFAULT_PEOPLE_POLICY, PeopleCollectionPolicy
from app.people.extract import ExtractionLimits
from app.services.company_people import CompanyPeopleService
from app.services.first_party_people import FirstPartyPeopleProvider
from tests.first_party_site import Site
from tests.mock_transport import streaming_response
from tests.people_corpus import TEAM_PAGE, card, grid, page
from tests.people_db_helpers import RING, PeopleHarness
from tests.people_helpers import TEST_KEY_V2, keyring
from tests.test_people_retention_db import age

pytestmark = pytest.mark.asyncio


# --- harness ------------------------------------------------------------------------


class GatedTransport(httpx.AsyncBaseTransport):
    """Holds every request for one URL until released."""

    def __init__(self, inner: httpx.AsyncBaseTransport, url: str) -> None:
        self.inner = inner
        self.url = url
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == self.url:
            self.entered.set()
            await self.release.wait()
        return await self.inner.handle_async_request(request)


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


def site_for(domain: str, team_html: str | None = None) -> Site:
    root = f"https://{domain}"
    s = Site()
    s.routes[f"{root}/robots.txt"] = lambda _r: streaming_response(
        200, content=b"User-agent: *\nAllow: /\n", headers={"content-type": "text/plain"}
    )
    team = (team_html or TEAM_PAGE).replace("acme.test", domain)
    return s.html(f"{root}/", page('<a href="/team">Our Team</a>')).html(f"{root}/team", team)


def service(
    people: PeopleHarness,
    transport: httpx.AsyncBaseTransport,
    *,
    ring=RING,
    policy: PeopleCollectionPolicy = DEFAULT_PEOPLE_POLICY,
    at: datetime | None = None,
    extraction: ExtractionLimits | None = None,
    **kwargs,
) -> CompanyPeopleService:
    provider = FirstPartyPeopleProvider(
        policy=policy,
        transport=transport,
        clock=(lambda: at) if at else (lambda: datetime.now(UTC)),
        **({"extraction": extraction} if extraction else {}),
    )
    return CompanyPeopleService(
        session_factory=lambda: AsyncSession(people.engine, expire_on_commit=False),
        keyring=ring,
        provider=provider,
        policy=policy,
        **kwargs,
    )


async def new_run(people: PeopleHarness, domain: str) -> uuid.UUID:
    async with people.session() as db:
        run, _ = await run_db.create_or_get_existing(
            db, request_id=str(uuid.uuid4()), domain=domain
        )
        await db.commit()
    return run.id


async def run_row(people: PeopleHarness, run_id: uuid.UUID):
    return (
        await people.rows(
            "SELECT status, collection_status, error_code, attempt FROM sourcing.people_runs "
            "WHERE id = :r",
            r=run_id,
        )
    )[0]


async def suppress(people, identifier, ring=RING):
    request = uuid.uuid4()
    people.requests.append(request)
    async with people.session() as db:
        await register_erasure(db, request_id=request, request_ref=f"T-{request.hex[:6]}")
        await erase(db, request_id=request, identifiers=[identifier], keyring=ring)
        await db.commit()


# --- the run --------------------------------------------------------------------------


async def test_a_run_collects_persists_and_finishes(people, caplog):
    caplog.set_level(logging.DEBUG)
    domain = people.domain()
    s = site_for(domain)
    run_id = await new_run(people, domain)
    outcome = await service(people, s.transport()).run(run_id)
    assert outcome is not None and outcome.verdict.status is C.OK
    assert outcome.report.outcome is O.SUCCEEDED and outcome.applied.people_written == 7
    # D20: orchestration stamps the batch with its lease epoch, so the
    # fetched, confident page is a qualifying observation.
    assert outcome.applied.page_observations_recorded == 1
    assert await run_row(people, run_id) == ("completed", "ok", None, 1)
    assert (await people.counts(domain))["persons"] == 7
    assert not any("linkedin" in hit for hit in s.hits)
    app_logs = " ".join(
        f"{r.getMessage()} {getattr(r, 'extra_fields', '')}"
        for r in caplog.records
        if r.name.startswith("app.")
    )
    for value in ("Jane", "Doe", f"jane@{domain}", "/team"):
        assert value not in app_logs


async def test_a_duplicate_delivery_does_nothing(people):
    domain = people.domain()
    run_id = await new_run(people, domain)
    svc = service(people, site_for(domain).transport())
    assert await svc.run(run_id) is not None
    assert await svc.run(run_id) is None
    assert (await people.counts(domain))["attempts"] == 1


async def test_two_workers_racing_for_one_run_claim_it_once(people):
    domain = people.domain()
    run_id = await new_run(people, domain)
    first = service(people, site_for(domain).transport())
    second = service(people, site_for(domain).transport())
    results = await asyncio.gather(first.run(run_id), second.run(run_id))
    assert sum(result is not None for result in results) == 1
    assert (await people.counts(domain))["attempts"] == 1


async def test_two_runs_for_one_company_never_collect_together(people):
    domain = people.domain()
    gated = GatedTransport(site_for(domain).transport(), f"https://{domain}/team")
    first_run, second_run = await new_run(people, domain), await new_run(people, domain)
    first = asyncio.create_task(service(people, gated).run(first_run))
    await gated.entered.wait()
    second = await service(people, site_for(domain).transport()).run(second_run)
    assert second.report.skip_reason is PeopleSkipReason.COLLECTION_IN_PROGRESS
    assert second.verdict.run_error_code is R.COLLECTION_IN_PROGRESS
    gated.release.set()
    assert (await first).verdict.status is C.OK


async def test_a_recent_complete_collection_is_reused_not_repeated(people):
    domain = people.domain()
    await service(people, site_for(domain).transport()).run(await new_run(people, domain))
    s = site_for(domain)
    again = await service(people, s.transport()).run(await new_run(people, domain))
    assert again.report.skip_reason is PeopleSkipReason.RECENTLY_COLLECTED
    assert again.verdict.status is C.OK and s.hits == []


async def test_retry_after_a_partial_run_collects_again(people):
    domain = people.domain()
    s = site_for(domain).html(
        f"https://{domain}/", page('<a href="/team">Team</a><a href="/leadership">Leadership</a>')
    )
    s.status(f"https://{domain}/leadership", 500)
    first = await service(people, s.transport()).run(await new_run(people, domain))
    assert first.verdict.status is C.PARTIAL
    healthy = site_for(domain)
    second = await service(people, healthy.transport()).run(await new_run(people, domain))
    assert second.report.outcome is O.SUCCEEDED and healthy.hits


# --- suppression before fetching ---------------------------------------------------------


async def test_a_suppressed_domain_is_never_requested(people):
    domain = people.domain()
    await suppress(people, ErasureIdentifier.domain(domain))
    s = site_for(domain)
    outcome = await service(people, s.transport()).run(await new_run(people, domain))
    assert outcome.verdict.run_error_code is R.DOMAIN_SUPPRESSED and s.hits == []


async def test_a_keyring_missing_a_ledger_version_fails_closed_before_fetching(people):
    domain = people.domain()
    await suppress(people, ErasureIdentifier.email(f"x@{domain}"))  # written under v2
    s = site_for(domain)
    stale_ring = keyring((3, "active", TEST_KEY_V2))
    outcome = await service(people, s.transport(), ring=stale_ring).run(
        await new_run(people, domain)
    )
    assert outcome.verdict.run_error_code is R.SUPPRESSION_UNAVAILABLE and s.hits == []


# --- suppression and erasure racing a collection --------------------------------------


async def _pause_before_persisting(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    reached, proceed = asyncio.Event(), asyncio.Event()
    original = orchestration.apply_people_batch

    async def paused(*args, **kwargs):
        reached.set()
        await proceed.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(orchestration, "apply_people_batch", paused)
    return reached, proceed


async def test_erasure_during_a_collection_is_honoured_at_persistence(people, monkeypatch):
    domain = people.domain()
    reached, proceed = await _pause_before_persisting(monkeypatch)
    task = asyncio.create_task(
        service(people, site_for(domain).transport()).run(await new_run(people, domain))
    )
    await reached.wait()  # fetched and extracted, not yet persisted
    await suppress(people, ErasureIdentifier.person(domain, "Jane Doe"))
    proceed.set()
    outcome = await task
    assert outcome.applied.people_suppressed == 1
    names = {
        row[0]
        for row in await people.rows(
            "SELECT display_name FROM sourcing.persons WHERE domain = :d", d=domain
        )
    }
    assert "Jane Doe" not in names and len(names) == 6


async def test_an_email_opt_out_between_discovery_and_persistence_drops_the_person(
    people, monkeypatch
):
    domain = people.domain()
    reached, proceed = await _pause_before_persisting(monkeypatch)
    task = asyncio.create_task(
        service(people, site_for(domain).transport()).run(await new_run(people, domain))
    )
    await reached.wait()
    await suppress(people, ErasureIdentifier.email(f"ola@{domain}"))
    proceed.set()
    await task
    assert (
        await people.scalar(
            "SELECT count(*) FROM sourcing.contact_channels WHERE domain = :d AND value_key = :v",
            d=domain,
            v=f"ola@{domain}",
        )
        == 0
    )
    assert (
        await people.scalar(
            "SELECT count(*) FROM sourcing.persons WHERE domain = :d AND name_key = :k",
            d=domain,
            k=name_key("Ola Nordmann"),
        )
        == 0
    )


# --- leases, cancellation and recovery ---------------------------------------------------


def short_lease_policy() -> PeopleCollectionPolicy:
    fp = orchestration.FP
    limits = replace(
        DEFAULT_PEOPLE_POLICY.limits_for(fp),
        deadline_seconds=3.0,
        lease_duration=timedelta(seconds=3.3),
    )
    return PeopleCollectionPolicy(providers={fp: limits})


# Room for both runs on a loaded machine (the stale run's timeout spans the
# winner's whole run): 20 + 2 s inside a 24 s lease. Heartbeats are made fast
# separately, so supersession is still noticed within a fraction of a second.
TAKEOVER_RUN = {"run_timeout_seconds": 20.0, "cancellation_allowance_seconds": 2.0}


def takeover_policy() -> PeopleCollectionPolicy:
    fp = orchestration.FP
    limits = replace(
        DEFAULT_PEOPLE_POLICY.limits_for(fp),
        deadline_seconds=18.0,
        lease_duration=timedelta(seconds=24),
    )
    return PeopleCollectionPolicy(providers={fp: limits})


async def test_a_worker_whose_lease_is_taken_over_writes_nothing(people, monkeypatch):
    real_heartbeat = orchestration._heartbeat
    monkeypatch.setattr(
        orchestration,
        "_heartbeat",
        lambda interval, renew, work: real_heartbeat(timedelta(seconds=0.1), renew, work),
    )
    domain = people.domain()
    policy = takeover_policy()
    gated = GatedTransport(site_for(domain).transport(), f"https://{domain}/team")
    stale_run = await new_run(people, domain)
    stale = asyncio.create_task(
        service(people, gated, policy=policy, **TAKEOVER_RUN).run(stale_run)
    )
    await gated.entered.wait()
    # The worker stalls; its lease is expired and another run takes over.
    await people.backdate(
        "UPDATE sourcing.people_collection_states "
        "SET lease_expires_at = now() - interval '1 second' WHERE domain = :d",
        d=domain,
    )
    winner = await service(people, site_for(domain).transport(), policy=policy, **TAKEOVER_RUN).run(
        await new_run(people, domain)
    )
    assert winner.verdict.status is C.OK
    before = await people.counts(domain)
    await asyncio.sleep(1.0)  # ~10 heartbeats: the stalled worker finds its lease superseded
    gated.release.set()
    outcome = await stale
    assert outcome.report.persist_error is PeoplePersistErrorCode.LEASE_LOST
    after = await people.counts(domain)
    assert {k: v for k, v in after.items() if k != "attempts"} == {
        k: v for k, v in before.items() if k != "attempts"
    }
    assert after["attempts"] == before["attempts"]  # the stale worker wrote nothing at all


async def test_a_stale_writer_is_refused_at_persistence(people, monkeypatch):
    domain = people.domain()
    reached, proceed = await _pause_before_persisting(monkeypatch)
    stale = asyncio.create_task(
        service(people, site_for(domain).transport()).run(await new_run(people, domain))
    )
    await reached.wait()
    await people.backdate(
        "UPDATE sourcing.people_collection_states "
        "SET lease_expires_at = now() - interval '1 second' WHERE domain = :d",
        d=domain,
    )
    proceed.set()
    outcome = await stale
    assert outcome.report.persist_error is PeoplePersistErrorCode.LEASE_LOST
    assert outcome.verdict.run_error_code is R.PERSISTENCE_FAILED
    assert (await people.counts(domain))["persons"] == 0


async def test_cancellation_while_fetching_leaves_nothing_and_recovery_finishes_it(people):
    domain = people.domain()
    gated = GatedTransport(site_for(domain).transport(), f"https://{domain}/team")
    run_id = await new_run(people, domain)
    svc = service(people, gated)
    task = asyncio.create_task(svc.run(run_id))
    await gated.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await people.counts(domain))["persons"] == 0
    assert (await run_row(people, run_id))[0] == "running"
    await _worker_died(people, domain)
    recovery = await svc.recover()
    assert run_id in recovery.rerun
    outcome = await service(people, site_for(domain).transport()).run(run_id)
    assert outcome.verdict.status is C.OK and outcome.attempt == 2
    assert await run_row(people, run_id) == ("completed", "ok", None, 2)


async def test_cancellation_while_persisting_rolls_back_everything(people, monkeypatch):
    domain = people.domain()
    reached, _proceed = await _pause_before_persisting(monkeypatch)
    task = asyncio.create_task(
        service(people, site_for(domain).transport()).run(await new_run(people, domain))
    )
    await reached.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    counts = await people.counts(domain)
    assert counts["persons"] == counts["attempts"] == counts["pages"] == 0


async def _worker_died(people, domain: str) -> None:
    """A dead worker's claim and lease simply run out."""
    await people.backdate(
        "UPDATE sourcing.people_runs SET claim_expires_at = now() - interval '1 second' "
        "WHERE domain = :d AND status = 'running'",
        d=domain,
    )
    await people.backdate(
        "UPDATE sourcing.people_collection_states "
        "SET lease_expires_at = now() - interval '1 second' WHERE domain = :d",
        d=domain,
    )


async def test_recovery_after_worker_death_and_abandonment_when_exhausted(people):
    domain = people.domain()
    run_id = await new_run(people, domain)
    async with people.session() as db:
        await run_db.claim_run(db, run_id=run_id, ttl=timedelta(minutes=10))
        await db.commit()  # ...and the worker dies here
    await _worker_died(people, domain)
    svc = service(people, site_for(domain).transport())
    assert run_id in (await svc.recover()).rerun
    assert (await svc.run(run_id)).attempt == 2

    dying = await new_run(people, domain)
    await people.backdate(
        "UPDATE sourcing.people_runs SET status = 'running', attempt = 3, "
        "claim_expires_at = now() - interval '1 second', started_at = now() WHERE id = :r",
        r=dying,
    )
    recovery = await svc.recover()
    assert recovery.abandoned >= 1
    assert (await run_row(people, dying))[:3] == ("failed", None, "run_abandoned")


# --- completeness and absence --------------------------------------------------------------

TWO = page(grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO"), card("Kim Lee", "CFO")))
ONE_LESS = page(grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO")))


async def scan(people, domain, html, *, at, extraction=None):
    from app.domain.people_budget import PeopleBudget

    provider = FirstPartyPeopleProvider(
        transport=site_for(domain, html).transport(),
        clock=lambda: at,
        **({"extraction": extraction} if extraction else {}),
    )
    result = await provider.collect(domain=domain, budget=PeopleBudget(DEFAULT_PEOPLE_POLICY))
    applied = await people.apply(await people.lease(domain), result.batch, report=result.report)
    return result, applied


async def kim_status(people, domain):
    async with people.session() as db:
        return (await _listing_statuses(db, domain, [name_key("Kim Lee")]))[name_key("Kim Lee")]


async def test_two_qualifying_scans_a_day_apart_retire_a_listing(people):
    """D20: the same unchanged revision, scanned by two independent runs at
    least 24 h apart, gives two qualifying observations."""
    domain = people.domain()
    now = datetime.now(UTC)
    await scan(people, domain, TWO, at=now - timedelta(hours=48))
    _, applied = await scan(people, domain, ONE_LESS, at=now - timedelta(hours=24))
    assert applied.absences_recorded == 1 and applied.page_observations_recorded == 1
    assert await kim_status(people, domain) is ListingStatus.LISTED  # one is not enough
    await scan(people, domain, ONE_LESS, at=now)
    assert await kim_status(people, domain) is ListingStatus.NO_LONGER_LISTED


async def test_scans_closer_than_a_day_do_not(people):
    domain = people.domain()
    now = datetime.now(UTC)
    await scan(people, domain, TWO, at=now - timedelta(hours=10))
    await scan(people, domain, ONE_LESS, at=now - timedelta(hours=5))
    await scan(people, domain, ONE_LESS, at=now)
    assert await kim_status(people, domain) is ListingStatus.LISTED


async def test_an_incomplete_parse_records_no_absence_and_a_later_complete_scan_does(people):
    domain = people.domain()
    now = datetime.now(UTC)
    await scan(people, domain, TWO, at=now - timedelta(hours=48))
    truncated, applied = await scan(
        people,
        domain,
        ONE_LESS,
        at=now - timedelta(hours=30),
        extraction=ExtractionLimits(max_html_chars=len(ONE_LESS) - 20),
    )
    assert truncated.report.stats.pages_truncated == 1 and applied.absences_recorded == 0
    _, applied = await scan(people, domain, ONE_LESS, at=now - timedelta(hours=24))
    assert applied.absences_recorded == 1


@pytest.mark.parametrize(
    "html",
    [
        page("<p>Our team page is being redesigned.</p>"),  # unsupported layout, zero people
        page(
            grid(card("Jane Doe", "CEO"), card("Jane Doe", "Engineer"), card("Ola Nordmann", "CTO"))
        ),  # ambiguous
    ],
)
async def test_zero_person_and_ambiguous_pages_never_mark_anyone_absent(people, html):
    domain = people.domain()
    now = datetime.now(UTC)
    await scan(people, domain, TWO, at=now - timedelta(hours=48))
    result, applied = await scan(people, domain, html, at=now - timedelta(hours=24))
    assert applied.absences_recorded == 0
    assert result.batch.pages == () or not any(p.complete for p in result.batch.pages)


async def test_a_collapse_is_withheld_not_recorded(people):
    domain = people.domain()
    now = datetime.now(UTC)
    many = page(grid(*(card(f"Person Number{chr(65 + i)}", "Engineer") for i in range(6))))
    few = page(grid(card("Person NumberA", "Engineer"), card("Person NumberB", "Engineer")))
    await scan(people, domain, many, at=now - timedelta(hours=48))
    _, applied = await scan(people, domain, few, at=now - timedelta(hours=24))
    assert applied.absences_recorded == 0 and applied.absences_withheld == 1


async def test_absence_needs_a_comparable_extractor_version(people):
    domain = people.domain()
    now = datetime.now(UTC)
    await scan(people, domain, TWO, at=now - timedelta(hours=48))
    await people.backdate(
        "UPDATE sourcing.people_evidence SET extractor_version = 'v0' WHERE revision_id IN "
        "(SELECT rv.id FROM sourcing.people_page_revisions rv JOIN sourcing.people_pages pg "
        "ON pg.id = rv.page_id WHERE pg.domain = :d)",
        d=domain,
    )
    _, applied = await scan(people, domain, ONE_LESS, at=now - timedelta(hours=24))
    assert applied.absences_recorded == 0


async def test_reordered_observations_converge(people):
    domain = people.domain()
    now = datetime.now(UTC)
    newer, _ = await scan(people, domain, TWO, at=now)
    older_html = TWO.replace("Jane Doe", "JANE DOE")
    await scan(people, domain, older_html, at=now - timedelta(hours=6))
    names = {
        row[0]
        for row in await people.rows(
            "SELECT display_name FROM sourcing.persons WHERE domain = :d", d=domain
        )
    }
    assert "Jane Doe" in names and "JANE DOE" not in names


# --- privacy and evidence -------------------------------------------------------------------


async def test_only_bounded_evidence_is_persisted(people):
    domain = people.domain()
    bio = "<p>Jane grew up by the sea and studied physics before founding three companies.</p>"
    html = TEAM_PAGE.replace(
        '<p class="role">Chief Executive Officer</p>',
        f'<p class="role">Chief Executive Officer</p>{bio}',
    )
    html = html.replace(
        "<head>",
        '<head><script type="application/ld+json">{"@type":"WebPage","name":"Team"}</script>',
    )
    await service(people, site_for(domain, html).transport()).run(await new_run(people, domain))
    excerpts = [
        row[0]
        for row in await people.rows(
            "SELECT e.excerpt FROM sourcing.people_evidence e "
            "JOIN sourcing.people_page_revisions rv ON rv.id = e.revision_id "
            "JOIN sourcing.people_pages pg ON pg.id = rv.page_id "
            "WHERE pg.domain = :d",
            d=domain,
        )
    ]
    assert excerpts
    for excerpt in excerpts:
        assert len(excerpt) <= 300
        assert "<" not in excerpt and "@type" not in excerpt and "physics" not in excerpt
    texts = " ".join(
        str(value)
        for row in await people.rows(
            "SELECT display_name FROM sourcing.persons WHERE domain = :d", d=domain
        )
        for value in row
    )
    assert "physics" not in texts


async def test_persisted_records_remain_erasable_and_purgeable(people):
    domain = people.domain()
    await service(people, site_for(domain).transport()).run(await new_run(people, domain))
    await suppress(people, ErasureIdentifier.domain(domain))
    counts = await people.counts(domain)
    assert counts["persons"] == counts["channels"] == counts["evidence"] == counts["pages"] == 0

    other = people.domain()
    await service(people, site_for(other).transport()).run(await new_run(people, other))
    await age(people, other, "120 days")
    for _ in range(20):
        async with people.session() as db:
            result = await purge(db, limit=1000)
            await db.commit()
        if not result.more_remaining:
            break
    counts = await people.counts(other)
    assert counts["persons"] == counts["evidence"] == counts["pages"] == 0


async def test_with_every_renewal_disabled_a_maximal_run_still_finishes(people, monkeypatch):
    """G4 heartbeat audit: under the timing invariant (run timeout plus
    cancellation inside the lease and claim TTLs) the fences alone are
    enough. Renewals are disabled; a run held close to its full timeout
    still persists and finishes - the heartbeats are redundant."""
    renewals = {"lease": 0, "claim": 0}

    async def no_lease_renewal(db, *, lease, duration):
        renewals["lease"] += 1
        return lease

    async def no_claim_renewal(db, *, claim, ttl):
        renewals["claim"] += 1

    monkeypatch.setattr(orchestration.lease_db, "renew_lease", no_lease_renewal)
    monkeypatch.setattr(orchestration.run_db, "renew_claim", no_claim_renewal)
    reached, proceed = await _pause_before_persisting(monkeypatch)

    domain = people.domain()
    gated = GatedTransport(site_for(domain).transport(), f"https://{domain}/team")
    # Run timeout + allowance (6.0 + 1.0 s) inside a 7.5 s lease and claim; the
    # heartbeats tick every 2.5 s. The holds below (4.0 s) cross a heartbeat in
    # each phase and leave 2 s of slack to the run timeout, so scheduler jitter
    # under a loaded machine cannot fail the run (G4.5).
    fp = orchestration.FP
    limits = replace(
        DEFAULT_PEOPLE_POLICY.limits_for(fp),
        deadline_seconds=5.5,
        lease_duration=timedelta(seconds=7.5),
    )
    svc = service(
        people,
        gated,
        policy=PeopleCollectionPolicy(providers={fp: limits}),
        claim_ttl=timedelta(seconds=7.5),
        run_timeout_seconds=6.0,
        cancellation_allowance_seconds=1.0,
    )
    run_id = await new_run(people, domain)
    task = asyncio.create_task(svc.run(run_id))
    await gated.entered.wait()
    await asyncio.sleep(3.0)  # fetching, past one lease heartbeat
    gated.release.set()
    await reached.wait()
    await asyncio.sleep(1.0)  # persistence starts late
    proceed.set()
    outcome = await task
    assert (
        renewals["lease"] >= 1 and renewals["claim"] >= 1
    )  # renewals were attempted, and did nothing
    assert outcome.finished and outcome.verdict.status is C.OK
    assert await run_row(people, run_id) == ("completed", "ok", None, 1)


async def test_a_configuration_that_could_outlive_its_lease_or_claim_is_refused(people):
    transport = site_for(people.domain()).transport()
    with pytest.raises(ValueError, match="lease and claim"):
        service(people, transport, run_timeout_seconds=200.0)  # lease is 180 s
    with pytest.raises(ValueError, match="lease and claim"):
        service(people, transport, claim_ttl=timedelta(seconds=60))
    with pytest.raises(ValueError, match="lease and claim"):
        service(people, transport, policy=short_lease_policy())  # 3.3 s lease, 120 s run
