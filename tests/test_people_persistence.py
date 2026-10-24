"""People batch persistence on real Postgres (DESIGN.md sections 7, 8, 11):
fencing, idempotency, order safety, identity quarantine, channel
separation, suppression inside the write transaction, absences and
rollback."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import people_ingest
from app.db import people_lease as lease_db
from app.db.people_errors import (
    PeopleDbErrorCode,
    StaleObservationError,
    classify_people_db_error,
    classify_people_persist_error,
)
from app.db.people_ingest import PeopleApplyStatus
from app.db.people_privacy import ErasureIdentifier, erase, register_erasure
from app.domain.people import PeopleInvariantError
from app.domain.people_identity import IdentityRejection
from app.domain.people_keys import name_key
from app.domain.people_outcomes import (
    PeopleFailureCode,
    PeoplePersistErrorCode,
    PeopleProviderOutcome,
    PeopleProviderReport,
    PeopleProviderStats,
)
from app.domain.people_suppression import SuppressionOrigin, SuppressionUnavailableError
from tests.people_db_helpers import (
    FP,
    RING,
    Card,
    Page,
    PeopleHarness,
    build_batch,
    now,
)
from tests.people_helpers import TEST_KEY_V1, TEST_KEY_V2, TEST_KEY_V3, keyring

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


async def suppress(people, *identifiers, ring=RING, origin=SuppressionOrigin.ERASURE_REQUEST):
    request = uuid.uuid4()
    people.requests.append(request)
    async with people.session() as db:
        await register_erasure(db, request_id=request, request_ref=f"T-{request.hex[:8]}")
        result = await erase(
            db, request_id=request, identifiers=list(identifiers), keyring=ring, origin=origin
        )
        await db.commit()
    return result


# --- writes ----------------------------------------------------------------------------


async def test_a_batch_writes_every_concept_separately(people):
    domain = people.domain()
    result = await people.ingest(
        domain,
        [
            Card(
                "Jane Doe",
                "VP Engineering",
                emails=(f"jane@{domain}",),
                profiles=("https://linkedin.com/in/jane-doe",),
            )
        ],
        company_emails=(f"press@{domain}",),
    )
    assert result.status is PeopleApplyStatus.APPLIED
    assert result.people_written == 1 and result.company_channels_written == 1
    counts = await people.counts(domain)
    assert counts == {
        "persons": 1,
        "affiliations": 1,
        "roles": 1,
        "channels": 3,
        "evidence": 5,  # affiliation, role, two person channels, company inbox
        "absences": 0,
        "revisions": 1,
        "pages": 1,
        "attempts": 1,
    }
    subjects = await people.rows(
        "SELECT subject, person_id IS NOT NULL, verification FROM sourcing.contact_channels "
        "WHERE domain = :d ORDER BY value_key",
        d=domain,
    )
    assert sorted(subjects) == [
        ("company", False, "unverified"),
        ("person", True, "unverified"),
        ("person", True, "unverified"),
    ]


async def test_evidence_always_cites_a_revision_of_the_same_domain(people):
    domain = people.domain()
    await people.ingest(
        domain,
        [Card("Jane Doe", "CEO", page="team"), Card("Ola Nordmann", "CTO", page="about")],
        pages=[Page("team"), Page("about")],
    )
    mismatched = await people.scalar(
        "SELECT count(*) FROM sourcing.people_evidence e "
        "JOIN sourcing.people_page_revisions rv ON rv.id = e.revision_id "
        "JOIN sourcing.people_pages pg ON pg.id = rv.page_id "
        "LEFT JOIN sourcing.person_affiliations a ON a.id = e.affiliation_id "
        "LEFT JOIN sourcing.persons p ON p.id = a.person_id "
        "WHERE pg.domain = :d AND e.affiliation_id IS NOT NULL AND p.domain <> pg.domain",
        d=domain,
    )
    assert mismatched == 0


async def test_replayed_batch_is_already_applied_and_writes_nothing(people):
    domain = people.domain()
    lease = await people.lease(domain)
    batch = build_batch(domain, [Card("Jane Doe", "CEO")])
    await people.apply(lease, batch)
    before = await people.counts(domain)
    again = await people.apply(lease, batch)
    assert again.status is PeopleApplyStatus.ALREADY_APPLIED
    assert await people.counts(domain) == before


async def test_reobservation_widens_windows_and_adds_no_rows(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO")])
    before = await people.counts(domain)
    await people.ingest(domain, [Card("Jane Doe", "CEO")])
    after = await people.counts(domain)
    assert after["persons"] == before["persons"] == 1
    assert after["evidence"] == before["evidence"]
    assert after["attempts"] == 2


# --- fencing -------------------------------------------------------------------------


async def test_a_superseded_worker_writes_nothing(people):
    domain = people.domain()
    stale = await people.lease(domain, duration=timedelta(milliseconds=1))
    await asyncio.sleep(0.05)
    await people.lease(domain)  # takeover bumps the epoch
    with pytest.raises(lease_db.PeopleLeaseLostError) as lost:
        await people.apply(stale, build_batch(domain, [Card("Jane Doe", "CEO")]))
    assert lost.value.reason is lease_db.PeopleLeaseLostReason.SUPERSEDED
    assert (await people.counts(domain))["persons"] == 0
    assert classify_people_persist_error(lost.value)[0] is PeoplePersistErrorCode.LEASE_LOST


async def test_an_expired_lease_writes_nothing(people):
    domain = people.domain()
    lease = await people.lease(domain, duration=timedelta(milliseconds=1))
    await asyncio.sleep(0.05)
    with pytest.raises(lease_db.PeopleLeaseLostError) as lost:
        await people.apply(lease, build_batch(domain, [Card("Jane Doe", "CEO")]))
    assert lost.value.reason is lease_db.PeopleLeaseLostReason.EXPIRED
    assert (await people.counts(domain))["attempts"] == 0


# --- order safety -----------------------------------------------------------------------


async def test_a_late_older_observation_never_overrides_newer_state(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "Head of Engineering")])
    await people.ingest(
        domain,
        [Card("JANE DOE", "Head of Engineering")],
        observed=now() - timedelta(hours=6),
    )
    row = (
        await people.rows(
            "SELECT display_name, first_observed_at < last_observed_at FROM sourcing.persons "
            "WHERE domain = :d",
            d=domain,
        )
    )[0]
    assert row == ("Jane Doe", True)  # newest display kept; window widened earlier


async def test_a_batch_older_than_retention_is_refused_whole(people):
    domain = people.domain()
    with pytest.raises(StaleObservationError) as stale:
        await people.ingest(domain, [Card("Jane Doe", "CEO")], observed=now() - timedelta(days=91))
    assert classify_people_persist_error(stale.value)[0] is PeoplePersistErrorCode.STALE_OBSERVATION
    assert (await people.counts(domain))["attempts"] == 0


async def test_failed_attempt_records_attempt_and_no_observations(people):
    domain = people.domain()
    lease = await people.lease(domain)
    report = PeopleProviderReport(
        FP,
        PeopleProviderOutcome.FAILED,
        failure_code=PeopleFailureCode.ROBOTS_UNAVAILABLE,
        stats=PeopleProviderStats(requests_made=2),
    )
    await people.apply(lease, build_batch(domain, [], pages=[]), report=report)
    counts = await people.counts(domain)
    assert counts["attempts"] == 1 and counts["persons"] == 0
    state = await people.rows(
        "SELECT consecutive_failures, last_usable_at FROM sourcing.people_collection_states "
        "WHERE domain = :d",
        d=domain,
    )
    assert state == [(1, None)]


async def test_a_failed_report_with_observations_is_refused():
    with pytest.raises(ValueError):
        people_ingest._check_inputs(
            lease_db.PeopleLease("a.test", FP, uuid.uuid4(), 1, now()),
            build_batch("a.test", [Card("Jane Doe", "CEO")]),
            PeopleProviderReport(
                FP, PeopleProviderOutcome.FAILED, failure_code=PeopleFailureCode.TIMEOUT
            ),
        )


async def test_a_name_key_that_does_not_match_its_display_name_is_refused():
    from dataclasses import replace

    batch = build_batch("a.test", [Card("Jane Doe", "CEO")])
    forged = replace(batch.people[0], display_name="Ola Nordmann")
    with pytest.raises(PeopleInvariantError):
        people_ingest._check_inputs(
            lease_db.PeopleLease("a.test", FP, uuid.uuid4(), 1, now()),
            replace(batch, people=(forged,), pages=batch.pages),
            people_ingest.PeopleProviderReport(
                FP, PeopleProviderOutcome.SUCCEEDED, stats=PeopleProviderStats(pages_read=1)
            ),
        )


# --- identity --------------------------------------------------------------------------


async def test_conflicting_identity_is_quarantined_with_its_channels(people):
    domain = people.domain()
    await people.ingest(domain, [Card("John Smith", "Software Engineer")])
    result = await people.ingest(
        domain, [Card("John Smith", "Sales Director", emails=(f"jsmith@{domain}",))]
    )
    assert result.people_written == 0
    assert [(r.name_key, r.reason) for r in result.quarantined] == [
        (name_key("John Smith"), IdentityRejection.CONFLICTS_WITH_EXISTING)
    ]
    counts = await people.counts(domain)
    assert counts["roles"] == 1 and counts["channels"] == 0
    stats = await people.scalar(
        "SELECT stats FROM sourcing.people_provider_attempts WHERE domain = :d "
        "ORDER BY recorded_at DESC LIMIT 1",
        d=domain,
    )
    assert stats["identity_conflict_existing"] == 1


async def test_a_channel_never_moves_to_another_person(people):
    domain = people.domain()
    shared = f"lead@{domain}"
    await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(shared,))])
    result = await people.ingest(domain, [Card("Ola Nordmann", "CTO", emails=(shared,))])
    assert result.quarantined[0].reason is IdentityRejection.CHANNEL_OWNED_BY_OTHER
    owners = await people.rows(
        "SELECT p.name_key FROM sourcing.contact_channels c JOIN sourcing.persons p "
        "ON p.id = c.person_id WHERE c.domain = :d",
        d=domain,
    )
    assert owners == [(name_key("Jane Doe"),)]


async def test_same_page_same_name_conflict_writes_neither(people):
    domain = people.domain()
    result = await people.ingest(
        domain,
        [
            Card("John Smith", "Engineer", emails=(f"js@{domain}",)),
            Card("John Smith", "Account Executive"),
            Card("Jane Doe", "CEO"),
        ],
    )
    assert result.people_written == 1
    assert (await people.counts(domain))["channels"] == 0


async def test_company_inbox_never_overlaps_a_person_channel(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))])
    result = await people.ingest(
        domain, [Card("Ola Nordmann", "CTO")], company_emails=(f"jane@{domain}",)
    )
    assert result.company_channels_dropped == 1
    rows = await people.rows(
        "SELECT subject FROM sourcing.contact_channels WHERE domain = :d", d=domain
    )
    assert rows == [("person",)]


async def test_the_database_refuses_a_person_channel_without_a_person(people):
    domain = people.domain()
    with pytest.raises(DBAPIError) as refused:
        async with people.engine.connect() as connection:
            await connection.execute(
                text(
                    "INSERT INTO sourcing.contact_channels (domain, subject, kind, value, "
                    "value_key, origin, first_observed_at, last_observed_at) VALUES "
                    "(:d, 'person', 'email', 'x@y.test', 'x@y.test', 'page_mailto', now(), now())"
                ),
                {"d": domain},
            )
    assert classify_people_db_error(refused.value)[0] is PeopleDbErrorCode.CHECK_VIOLATION
    assert "x@y.test" not in str(classify_people_db_error(refused.value))


# --- suppression -----------------------------------------------------------------------


async def test_suppressed_person_is_never_written(people):
    domain = people.domain()
    await suppress(people, ErasureIdentifier.person(domain, "Jane Doe"))
    result = await people.ingest(domain, [Card("Jane Doe", "CEO"), Card("Ola Nordmann", "CTO")])
    assert result.people_suppressed == 1 and result.people_written == 1
    names = await people.rows("SELECT name_key FROM sourcing.persons WHERE domain = :d", d=domain)
    assert names == [(name_key("Ola Nordmann"),)]


async def test_a_suppressed_email_drops_its_whole_person(people):
    domain = people.domain()
    await suppress(people, ErasureIdentifier.email(f"jane@{domain}"))
    result = await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))])
    assert result.people_suppressed == 1
    assert (await people.counts(domain))["persons"] == 0


async def test_suppression_written_under_an_old_key_still_matches_after_rotation(people):
    domain = people.domain()
    old = keyring((1, "active", TEST_KEY_V1))
    await suppress(people, ErasureIdentifier.person(domain, "Jane Doe"), ring=old)
    rotated = keyring(
        (1, "verify", TEST_KEY_V1), (2, "verify", TEST_KEY_V2), (3, "active", TEST_KEY_V3)
    )
    lease = await people.lease(domain)
    result = await people.apply(lease, build_batch(domain, [Card("Jane Doe", "CEO")]), ring=rotated)
    assert result.people_suppressed == 1


async def test_any_domain_suppression_blocks_every_domain(people):
    first, second = people.domain(), people.domain()
    await suppress(people, ErasureIdentifier.person_any_domain("José Núñez"))
    for domain in (first, second):
        result = await people.ingest(domain, [Card("JOSE NUNEZ", "CFO")])
        assert result.people_suppressed == 1


async def test_missing_key_version_fails_closed(people):
    domain = people.domain()
    await suppress(
        people, ErasureIdentifier.email(f"x@{domain}"), ring=keyring((1, "active", TEST_KEY_V1))
    )
    lease = await people.lease(domain)
    with pytest.raises(SuppressionUnavailableError):
        await people.apply(
            lease,
            build_batch(domain, [Card("Jane Doe", "CEO")]),
            ring=keyring((2, "active", TEST_KEY_V2)),
        )
    assert (await people.counts(domain))["persons"] == 0


async def test_a_suppressed_domain_writes_no_observation(people):
    domain = people.domain()
    await suppress(
        people, ErasureIdentifier.domain(domain), origin=SuppressionOrigin.DOMAIN_OPT_OUT
    )
    result = await people.ingest(
        domain, [Card("Jane Doe", "CEO")], company_emails=(f"info@{domain}",)
    )
    assert result.domain_suppressed
    counts = await people.counts(domain)
    assert counts["pages"] == counts["persons"] == counts["channels"] == 0
    assert counts["attempts"] == 1


async def test_a_page_listing_only_suppressed_people_is_not_stored(people):
    domain = people.domain()
    await suppress(people, ErasureIdentifier.person(domain, "Jane Doe"))
    await people.ingest(
        domain, [Card("Jane Doe", "CEO", page="team/jane-doe")], pages=[Page("team/jane-doe")]
    )
    assert (await people.counts(domain))["pages"] == 0


# --- absences ------------------------------------------------------------------------


async def test_complete_revision_records_absence_of_previously_listed_people(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO"), Card("Ola Nordmann", "CTO")])
    result = await people.ingest(domain, [Card("Jane Doe", "CEO")], pages=[Page(revision="r2")])
    assert result.absences_recorded == 1
    absent = await people.rows(
        "SELECT p.name_key FROM sourcing.person_listing_absences ab JOIN sourcing.persons p "
        "ON p.id = ab.person_id WHERE p.domain = :d",
        d=domain,
    )
    assert absent == [(name_key("Ola Nordmann"),)]


async def test_incomplete_revision_records_no_absence(people):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO"), Card("Ola Nordmann", "CTO")])
    result = await people.ingest(
        domain, [Card("Jane Doe", "CEO")], pages=[Page(revision="r2", complete=False)]
    )
    assert result.absences_recorded == 0


async def test_quarantined_name_still_listed_is_not_absent(people):
    domain = people.domain()
    await people.ingest(domain, [Card("John Smith", "Engineer"), Card("Jane Doe", "CEO")])
    result = await people.ingest(
        domain,
        [Card("John Smith", "Sales Director"), Card("Jane Doe", "CEO")],
        pages=[Page(revision="r2")],
    )
    assert len(result.quarantined) == 1 and result.absences_recorded == 0


# --- rollback ------------------------------------------------------------------------


async def test_a_failure_mid_batch_rolls_back_everything(people, monkeypatch):
    domain = people.domain()
    original = people_ingest._write_evidence
    calls = {"n": 0}

    async def failing(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("injected")
        return await original(*args, **kwargs)

    monkeypatch.setattr(people_ingest, "_write_evidence", failing)
    with pytest.raises(RuntimeError):
        await people.ingest(domain, [Card("Jane Doe", "CEO"), Card("Ola Nordmann", "CTO")])
    counts = await people.counts(domain)
    assert all(value == 0 for value in counts.values())


# --- history guards ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("UPDATE sourcing.persons SET name_key = repeat('a', 64) WHERE domain = :d", "immutable"),
        ("UPDATE sourcing.persons SET domain = 'other.test' WHERE domain = :d", "immutable"),
        (
            "UPDATE sourcing.persons SET last_observed_at = last_observed_at - interval '1 day' "
            "WHERE domain = :d",
            "only move later",
        ),
        (
            "UPDATE sourcing.people_page_revisions SET complete = false WHERE page_id IN "
            "(SELECT id FROM sourcing.people_pages WHERE domain = :d)",
            "only become true",
        ),
        (
            "UPDATE sourcing.people_evidence SET excerpt = 'forged' WHERE revision_id IN "
            "(SELECT rv.id FROM sourcing.people_page_revisions rv JOIN sourcing.people_pages pg "
            "ON pg.id = rv.page_id WHERE pg.domain = :d)",
            "immutable",
        ),
        (
            "UPDATE sourcing.contact_channels SET verification = 'verified' WHERE domain = :d",
            "immutable",
        ),
        ("TRUNCATE sourcing.persons CASCADE", "cannot be truncated"),
    ],
)
async def test_history_guards_refuse_rewrites_even_by_the_owner(people, statement, message):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))])
    with pytest.raises(DBAPIError) as refused:
        async with people.engine.connect() as connection:
            await connection.execute(text(statement), {"d": domain})
    assert message in str(refused.value.orig)
    assert "Jane" not in str(refused.value.orig) and domain not in str(refused.value.orig)
    assert classify_people_db_error(refused.value)[0] is PeopleDbErrorCode.GUARD_REFUSED


# --- concurrency with erasure ----------------------------------------------------------------


async def test_erasure_committed_first_is_seen_by_a_waiting_batch(people):
    domain = people.domain()
    lease = await people.lease(domain)
    request = uuid.uuid4()
    people.requests.append(request)
    async with people.session() as eraser:
        await register_erasure(eraser, request_id=request, request_ref="T-1")
        await eraser.commit()
        await erase(
            eraser,
            request_id=request,
            identifiers=[ErasureIdentifier.person(domain, "Jane Doe")],
            keyring=RING,
        )
        # The erase holds the exclusive write lock until commit: the batch
        # blocks on its shared lock.
        batch_task = asyncio.create_task(
            people.apply(lease, build_batch(domain, [Card("Jane Doe", "CEO")]))
        )
        await asyncio.sleep(0.3)
        assert not batch_task.done()
        await eraser.commit()
    result = await batch_task
    assert result.people_suppressed == 1
    assert (await people.counts(domain))["persons"] == 0


async def test_batch_committed_first_is_erased_by_a_waiting_erasure(people):
    domain = people.domain()
    lease = await people.lease(domain)
    request = uuid.uuid4()
    people.requests.append(request)
    async with people.session() as eraser:
        await register_erasure(eraser, request_id=request, request_ref="T-2")
        await eraser.commit()
    async with people.session() as writer:
        await people_ingest.apply_people_batch(
            writer,
            lease=lease,
            batch=build_batch(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))]),
            report=people_ingest.PeopleProviderReport(
                FP, PeopleProviderOutcome.SUCCEEDED, stats=PeopleProviderStats(pages_read=1)
            ),
            keyring=RING,
            attestor=None,
        )

        async def erase_now():
            async with people.session() as eraser:
                result = await erase(
                    eraser,
                    request_id=request,
                    identifiers=[ErasureIdentifier.person(domain, "Jane Doe")],
                    keyring=RING,
                )
                await eraser.commit()
                return result

        erase_task = asyncio.create_task(erase_now())
        await asyncio.sleep(0.3)
        assert not erase_task.done()
        await writer.commit()
    result = await erase_task
    # Its first preview ran before the batch committed, so the first erase
    # call - which waited on the batch's lock - found a person with an email
    # it had no key for, refused (derived keys missing) and was retried from
    # a fresh preview. Nothing survives, and the email is suppressed too.
    assert result.persons_deleted == 1 and result.channels_deleted == 1
    assert (await people.counts(domain))["persons"] == 0
    kinds = await people.rows(
        "SELECT kind FROM sourcing.people_suppressions WHERE erasure_request_id = :r ORDER BY kind",
        r=request,
    )
    assert kinds == [("email",), ("person",)]


async def test_channel_upsert_never_touches_another_owners_row(people):
    """Defense in depth below the quarantine: even called directly, the
    upsert refuses a value stored for someone else."""
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))])
    batch = build_batch(domain, [Card("Ola Nordmann", "CTO", emails=(f"jane@{domain}",))])
    (channel,) = batch.people[0].channels
    async with people.session() as db:
        with pytest.raises(PeopleInvariantError):
            await people_ingest._write_channel(db, domain, uuid.uuid4(), channel, observed=now())
        await db.rollback()
