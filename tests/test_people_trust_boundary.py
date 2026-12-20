"""G4.5 / D21: a caller of the persistence API cannot manufacture qualifying
page observations (absence evidence) without a real fetch in the attempt
it writes under (DESIGN.md sections 24 and 25).

- the attestor itself: binding, tampering, replay, page swaps, lifetime;
- the provider: only confidently and fully parsed pages it fetched are
  attested;
- persistence: forged, re-stamped, cross-run, cross-attempt, cross-epoch,
  swapped and tampered batches record nothing;
- orchestration: cancellation and stale-lease takeover; no key, tag or
  fetch id in logs, reports or rows;
- the call sites allowed to open, sign and verify.

All names are invented; no live network."""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

import app.services.company_people as orchestration
from app.db.people_ingest import _listing_statuses
from app.db.people_privileges import PEOPLE_TABLES
from app.domain.people import (
    AffiliationKind,
    ListingStatus,
    ObservedAffiliation,
    ObservedPerson,
    PageObservation,
    PeopleBatch,
    PeopleProvider,
)
from app.domain.people_attestation import (
    AttemptIdentity,
    open_attempt_attestor,
)
from app.domain.people_keys import name_key, revision_hash
from tests.mock_transport import streaming_response
from tests.people_corpus import card, grid, page
from tests.people_db_helpers import PeopleHarness, attest_as_provider
from tests.people_helpers import evidence
from tests.test_people_orchestration import new_run, service, site_for
from tests.test_people_page_observations import (
    THREE,
    TRUNCATING,
    TWO,
    attempt,
    collect,
    kim,
    observations,
    scan,
)

pytestmark = pytest.mark.asyncio

NOW = datetime.now(UTC)
ROOT = Path(__file__).resolve().parents[1]
LEADERSHIP = page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO")))


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


def forged_batch(domain: str, *, at: datetime) -> PeopleBatch:
    """A batch no provider produced: a complete /team page listing Jane and
    Ola (not Kim)."""
    url = f"https://{domain}/team"
    revision = revision_hash([("forged", at.isoformat())])
    found = tuple(
        ObservedPerson(
            domain=domain,
            name_key=name_key(name),
            display_name=name,
            affiliations=(
                ObservedAffiliation(
                    AffiliationKind.STAFF,
                    (),
                    (replace(evidence(page=url, excerpt=f"{name} CEO"), revision_hash=revision),),
                ),
            ),
        )
        for name in ("Jane Doe", "Ola Nordmann")
    )
    return PeopleBatch(
        domain=domain,
        provider=PeopleProvider.FIRST_PARTY,
        observed_at=at,
        pages=(
            PageObservation(
                normalized_url=url,
                revision_hash=revision,
                complete=True,
                listed_name_keys=frozenset(p.name_key for p in found),
                extractor_version="v1",
            ),
        ),
        people=found,
    )


def _identity() -> AttemptIdentity:
    return AttemptIdentity(run_id=uuid.UUID(int=1), claim_attempt=1, lease_epoch=1)


# --- the provider ----------------------------------------------------------------------


def _by_path(batch: PeopleBatch) -> dict[str, PageObservation]:
    return {p.normalized_url.rsplit("/", 1)[-1]: p for p in batch.pages}


async def test_the_provider_attests_only_confident_pages_it_fetched():
    domain = "attest.test"
    run = _identity()

    clean = await collect(domain, TWO, at=NOW, attestor=open_attempt_attestor(run))
    assert _by_path(clean.batch)["team"].attestation is not None

    truncated = await collect(
        domain, TWO, at=NOW, attestor=open_attempt_attestor(run), extraction=TRUNCATING
    )
    team = _by_path(truncated.batch)["team"]
    assert not team.complete and team.attestation is None

    conflicting = page(grid(card("Jane Doe", "Software Engineer"), card("Mei Chen", "COO")))
    ambiguous = await collect(
        domain, TWO, at=NOW, attestor=open_attempt_attestor(run), extra={"about": conflicting}
    )
    assert all(p.attestation is None for p in ambiguous.batch.pages)

    layout = await collect(
        domain, page("<p>Being redesigned.</p>"), at=NOW, attestor=open_attempt_attestor(run)
    )
    assert all(p.attestation is None for p in layout.batch.pages)

    partial = await collect(
        domain,
        TWO,
        at=NOW,
        attestor=open_attempt_attestor(run),
        extra={"leadership": THREE},
        routes={f"https://{domain}/leadership": lambda _r: streaming_response(500)},
    )
    assert partial.report.outcome.value == "partial"
    assert set(_by_path(partial.batch)) == {"team"}  # the failed page is not in the batch
    assert _by_path(partial.batch)["team"].attestation is not None

    failed = await collect(
        domain,
        TWO,
        at=NOW,
        attestor=open_attempt_attestor(run),
        routes={f"https://{domain}/robots.txt": lambda _r: streaming_response(503)},
    )
    assert failed.batch.pages == ()

    unattested = await collect(domain, TWO, at=NOW)  # no attestor: nothing is attested
    assert all(p.attestation is None for p in unattested.batch.pages)


# --- the persistence API ------------------------------------------------------------------


async def test_a_genuine_qualifying_fetch_is_accepted(people):
    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW, attestor=attestor)
    applied = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert applied.page_observations_recorded == 1
    assert applied.page_observations_unattested == 0


async def test_a_forged_batch_records_no_qualifying_observation(people):
    domain = people.domain()
    lease = await people.lease(domain)
    applied = await people.apply(lease, forged_batch(domain, at=NOW), attest=False)
    assert applied.page_observations_recorded == 0
    assert applied.page_observations_unattested == 1
    assert await observations(people, domain) == 0


async def test_forged_batches_cannot_retire_a_real_person(people):
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=72))  # Kim really listed
    for hours in (48, 0):
        lease = await people.lease(domain)
        await people.apply(
            lease, forged_batch(domain, at=NOW - timedelta(hours=hours)), attest=False
        )
    async with people.session() as db:
        status = (await _listing_statuses(db, domain, [name_key("Kim Lee")]))[name_key("Kim Lee")]
    assert status is ListingStatus.LISTED


async def test_a_real_batch_re_stamped_under_a_later_lease_is_not_a_fresh_scan(people):
    """Cached provider output applied under a later lease, with that lease's
    attestor or with the original (still open) one."""
    domain = people.domain()
    first_lease, first = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW - timedelta(hours=30), attestor=first)
    await people.apply(first_lease, result.batch, report=result.report, attestor=first)
    for later_attestor in ("own", "original"):
        later = await people.lease(domain)
        applied = await people.apply(
            later,
            result.batch,
            report=result.report,
            attestor=people.attestor(later) if later_attestor == "own" else first,
        )
        assert applied.page_observations_recorded == 0
        assert applied.page_observations_unattested == 1
    assert await observations(people, domain) == 1


@pytest.mark.parametrize("wrong", ["run", "claim_attempt", "lease_epoch", "closed"])
async def test_an_attestor_for_any_other_attempt_is_refused(people, wrong):
    """Even a correctly signed batch is refused unless its attestor is this
    lease's run and epoch and the run's live claim attempt."""
    domain = people.domain()
    lease = await people.lease(domain)
    real = people.attestor(lease).identity
    if wrong == "run":
        other = await people.lease(people.domain())
        identity = replace(real, run_id=other.run_id)
    elif wrong in ("claim_attempt", "lease_epoch"):
        identity = replace(real, **{wrong: getattr(real, wrong) + 1})
    else:
        identity = real
    attestor = open_attempt_attestor(identity)
    batch = attest_as_provider(attestor, forged_batch(domain, at=NOW))
    if wrong == "closed":
        attestor.close()
    applied = await people.apply(lease, batch, attestor=attestor)
    assert applied.page_observations_recorded == 0
    assert applied.page_observations_unattested == 1


async def test_a_superseded_claim_attempt_is_refused(people):
    """The run was re-claimed (a later attempt): the earlier attempt's
    attestor no longer matches the run's live claim."""
    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW, attestor=attestor)
    await people.backdate(
        "UPDATE sourcing.people_runs SET attempt = attempt + 1 WHERE id = :r", r=lease.run_id
    )
    applied = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert applied.page_observations_recorded == 0
    assert applied.page_observations_unattested == 1


async def test_a_finished_run_is_refused(people):
    """The claim attempt still matches, but the run is no longer running."""
    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW, attestor=attestor)
    await people.backdate(
        "UPDATE sourcing.people_runs SET status = 'completed' WHERE id = :r", r=lease.run_id
    )
    applied = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert applied.page_observations_recorded == 0
    assert applied.page_observations_unattested == 1


async def test_swapped_or_modified_pages_are_refused(people):
    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW, attestor=attestor, extra={"leadership": LEADERSHIP})
    pages = _by_path(result.batch)
    team, leadership = pages["team"], pages["leadership"]
    assert team.attestation is not None and leadership.attestation is not None
    swapped = replace(
        result.batch,
        pages=tuple(
            replace(
                p,
                attestation=(leadership if p is team else team).attestation,
            )
            for p in result.batch.pages
            if p in (team, leadership)
        )
        + tuple(p for p in result.batch.pages if p not in (team, leadership)),
    )
    applied = await people.apply(lease, swapped, report=result.report, attestor=attestor)
    assert applied.page_observations_recorded == 0
    assert applied.page_observations_unattested == 2

    lease, attestor = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW, attestor=attestor)
    versioned = replace(
        result.batch, pages=tuple(replace(p, extractor_version="v3") for p in result.batch.pages)
    )
    applied = await people.apply(lease, versioned, report=result.report, attestor=attestor)
    assert applied.page_observations_recorded == 0 and applied.page_observations_unattested == 1
    assert await observations(people, domain) == 0


async def test_a_replayed_receipt_creates_no_second_observation(people):
    domain = people.domain()
    lease, attestor = await attempt(people, domain)
    result = await collect(domain, TWO, at=NOW, attestor=attestor)
    first = await people.apply(
        lease, result.batch, report=result.report, attestor=attestor, release=False
    )
    assert first.page_observations_recorded == 1
    # The attestor already consumed this fetch: a replay cannot use it again,
    # even before the attempt row or the unique key are consulted.
    team = _by_path(result.batch)["team"]
    assert team.extractor_version is not None
    assert not attestor.verify(
        team.attestation,
        url=team.normalized_url,
        revision_hash=team.revision_hash,
        extractor_version=team.extractor_version,
    )
    again = await people.apply(lease, result.batch, report=result.report, attestor=attestor)
    assert again.status.value == "already_applied"
    assert await observations(people, domain) == 1


# --- orchestration: cancellation, takeover, secrecy ---------------------------------------


def _capture(monkeypatch, *, pause: bool = False):
    """Records each attestor orchestration opens and what it persists;
    optionally pauses before persisting."""
    seen: dict = {"attestors": [], "applied": []}
    reached, proceed = asyncio.Event(), asyncio.Event()
    open_original = orchestration.open_attempt_attestor
    apply_original = orchestration.apply_people_batch

    def opened(identity):
        attestor = open_original(identity)
        seen["attestors"].append(attestor)
        seen["key"] = attestor._key
        return attestor

    async def applying(*args, **kwargs):
        seen["applied"].append(kwargs)
        if pause:
            reached.set()
            await proceed.wait()
        return await apply_original(*args, **kwargs)

    monkeypatch.setattr(orchestration, "open_attempt_attestor", opened)
    monkeypatch.setattr(orchestration, "apply_people_batch", applying)
    return seen, reached, proceed


async def test_a_cancelled_attempt_leaves_nothing_that_can_be_applied_later(people, monkeypatch):
    domain = people.domain()
    seen, reached, _ = _capture(monkeypatch, pause=True)
    task = asyncio.create_task(
        service(people, site_for(domain).transport()).run(await new_run(people, domain))
    )
    await reached.wait()  # fetched, attested, not yet persisted
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (attestor,) = seen["attestors"]
    assert not attestor.is_open  # the key died with the attempt
    captured = seen["applied"][0]
    # A zombie of the cancelled attempt, under its still-valid lease and live claim:
    applied = await people.apply(
        captured["lease"], captured["batch"], report=captured["report"], attestor=attestor
    )
    assert applied.page_observations_recorded == 0 and applied.page_observations_unattested >= 1
    assert await observations(people, domain) == 0


async def test_a_stale_lease_takeover_cannot_use_the_old_attempts_batch(people, monkeypatch):
    domain = people.domain()
    seen, reached, proceed = _capture(monkeypatch, pause=True)
    task = asyncio.create_task(
        service(people, site_for(domain).transport()).run(await new_run(people, domain))
    )
    await reached.wait()
    stale = seen["applied"][0]
    await people.backdate(
        "UPDATE sourcing.people_collection_states "
        "SET lease_expires_at = now() - interval '1 second' WHERE domain = :d",
        d=domain,
    )
    for which in ("new", "old"):
        takeover = await people.lease(domain)
        applied = await people.apply(
            takeover,
            stale["batch"],
            report=stale["report"],
            attestor=people.attestor(takeover) if which == "new" else stale["attestor"],
        )
        assert applied.page_observations_recorded == 0
        assert applied.page_observations_unattested >= 1
    proceed.set()
    outcome = await task  # the stale worker is fenced out at persistence
    assert outcome.report.persist_error.value == "lease_lost"
    assert await observations(people, domain) == 0


async def test_no_key_tag_or_fetch_id_reaches_logs_reports_or_rows(people, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    domain = people.domain()
    seen, _, _ = _capture(monkeypatch)
    outcome = await service(people, site_for(domain).transport()).run(await new_run(people, domain))
    assert outcome.applied.page_observations_recorded >= 1
    batch = seen["applied"][0]["batch"]
    secrets = [seen["key"].hex(), base64.b64encode(seen["key"]).decode()]
    for p in batch.pages:
        if p.attestation is not None:
            secrets += [
                p.attestation.fetch_id,
                p.attestation.tag.hex(),
                base64.b64encode(p.attestation.tag).decode(),
            ]
    assert len(secrets) > 2
    shown = caplog.text + repr(outcome) + repr(batch) + repr(seen["applied"][0]["report"])
    rows = []
    for table in PEOPLE_TABLES:
        rows.append(
            await people.scalar(
                f"SELECT coalesce(string_agg(row_to_json(t)::text, ''), '') FROM sourcing.{table} t"
            )
        )
    stored = "".join(rows)
    assert domain in stored  # the dump does include this run's rows
    for secret in secrets:
        assert secret not in shown and secret not in stored


async def test_listing_status_still_needs_two_genuine_scans(people):
    """Regression: the attested path still retires a person on two genuine,
    qualifying scans 24 h apart (D20 unchanged)."""
    domain = people.domain()
    await scan(people, domain, THREE, at=NOW - timedelta(hours=60))
    await scan(people, domain, TWO, at=NOW - timedelta(hours=30))
    await scan(people, domain, TWO, at=NOW)
    assert await kim(people, domain) is ListingStatus.NO_LONGER_LISTED
