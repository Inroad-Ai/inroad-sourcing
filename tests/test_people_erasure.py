"""Erasure and opt-out (DESIGN.md 8.2, 8.4, 18.1; D16, D18, D19) on real
Postgres: request-level audit with completion state and counts, derived
keys, atomicity, idempotent retry, conflicts, and suppression that
survives deletion."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.people_errors import PeopleDbErrorCode
from app.db.people_privacy import (
    _ERASE,
    ErasureIdentifier,
    ErasureStatus,
    PeopleErasureError,
    erase,
    preview_erasure,
    register_erasure,
)
from app.domain.people_suppression import SuppressionOrigin
from tests.people_db_helpers import RING, Card, Page, PeopleHarness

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


def new_request(people) -> uuid.UUID:
    request = uuid.uuid4()
    people.requests.append(request)
    return request


async def run_erasure(people, request, identifiers, **kwargs):
    async with people.session() as db:
        await register_erasure(db, request_id=request, request_ref=f"T-{request.hex[:8]}")
        result = await erase(
            db, request_id=request, identifiers=identifiers, keyring=RING, **kwargs
        )
        await db.commit()
    return result


async def seed(people, domain):
    await people.ingest(
        domain,
        [
            Card(
                "Jane Doe",
                "CEO",
                page="team/jane-doe",
                emails=(f"jane@{domain}",),
                profiles=("https://linkedin.com/in/jane-doe-" + domain.split(".")[0],),
            ),
            Card("Ola Nordmann", "CTO", page="team"),
        ],
        pages=[Page("team"), Page("team/jane-doe")],  # the inbox cites /team
        company_emails=(f"press@{domain}",),
    )


# --- requests ------------------------------------------------------------------------


async def test_registration_is_idempotent_and_conflicts_are_refused(people):
    request = new_request(people)
    async with people.session() as db:
        assert await register_erasure(db, request_id=request, request_ref="TICKET-1") is (
            ErasureStatus.RECEIVED
        )
        assert await register_erasure(db, request_id=request, request_ref="TICKET-1") is (
            ErasureStatus.RECEIVED
        )
        with pytest.raises(PeopleErasureError) as conflict:
            await register_erasure(db, request_id=request, request_ref="TICKET-2")
        assert conflict.value.code is PeopleDbErrorCode.REQUEST_CONFLICT
        with pytest.raises(PeopleErasureError) as invalid:
            await register_erasure(db, request_id=uuid.uuid4(), request_ref="jane@acme.com")
        assert invalid.value.code is PeopleDbErrorCode.INVALID_INPUT
        await db.commit()


async def test_an_unregistered_request_cannot_erase(people):
    async with people.session() as db:
        with pytest.raises(PeopleErasureError) as unknown:
            await erase(
                db,
                request_id=uuid.uuid4(),
                identifiers=[ErasureIdentifier.email("x@y.test")],
                keyring=RING,
            )
    assert unknown.value.code is PeopleDbErrorCode.UNKNOWN_REQUEST


# --- erasure -------------------------------------------------------------------------


async def test_erasure_by_email_removes_the_person_and_suppresses_every_identifier(people):
    domain = people.domain()
    await seed(people, domain)
    request = new_request(people)
    result = await run_erasure(people, request, [ErasureIdentifier.email(f"jane@{domain}")])
    assert (result.persons_deleted, result.affiliations_deleted, result.roles_deleted) == (1, 1, 1)
    assert result.channels_deleted == 2 and result.suppressions_added == 3
    assert (result.revisions_deleted, result.pages_deleted) == (1, 1)  # /team/jane-doe was hers
    assert not result.replayed
    remaining = await people.rows(
        "SELECT name_key FROM sourcing.persons WHERE domain = :d", d=domain
    )
    assert len(remaining) == 1  # Ola stays
    inbox = await people.rows(
        "SELECT subject FROM sourcing.contact_channels WHERE domain = :d", d=domain
    )
    assert inbox == [("company",)]  # press@ untouched
    kinds = await people.rows(
        "SELECT kind, subject_id IS NOT NULL FROM sourcing.people_suppressions "
        "WHERE erasure_request_id = :r ORDER BY kind",
        r=request,
    )
    assert kinds == [("email", True), ("person", True), ("profile", True)]
    subjects = await people.scalar(
        "SELECT count(DISTINCT subject_id) FROM sourcing.people_suppressions "
        "WHERE erasure_request_id = :r",
        r=request,
    )
    assert subjects == 1  # one subject: all three keys are hers
    audit = (
        await people.rows(
            "SELECT status, completed_at IS NOT NULL, executed_by, persons_deleted, "
            "suppressions_added FROM sourcing.people_erasure_requests WHERE id = :r",
            r=request,
        )
    )[0]
    assert audit[0] == "completed" and audit[1] and audit[2] and audit[3:] == (1, 3)


async def test_suppression_survives_deletion_and_blocks_recollection(people):
    domain = people.domain()
    await seed(people, domain)
    await run_erasure(people, new_request(people), [ErasureIdentifier.person(domain, "Jane Doe")])
    result = await people.ingest(
        domain, [Card("Jane Doe", "CEO"), Card("Ola Nordmann", "CTO")], pages=[Page(revision="r9")]
    )
    assert result.people_suppressed == 1
    names = await people.rows(
        "SELECT display_name FROM sourcing.persons WHERE domain = :d", d=domain
    )
    assert names == [("Ola Nordmann",)]


async def test_a_replayed_completed_request_changes_nothing(people):
    domain = people.domain()
    await seed(people, domain)
    request = new_request(people)
    identifiers = [ErasureIdentifier.person(domain, "Jane Doe")]
    first = await run_erasure(people, request, identifiers)
    async with people.session() as db:
        again = await erase(db, request_id=request, identifiers=identifiers, keyring=RING)
        await db.commit()
    assert again.replayed
    assert (again.persons_deleted, again.suppressions_added) == (
        first.persons_deleted,
        first.suppressions_added,
    )
    rows = await people.scalar(
        "SELECT count(*) FROM sourcing.people_suppressions WHERE erasure_request_id = :r", r=request
    )
    assert rows == first.suppressions_added


async def test_replaying_a_request_with_other_keys_is_a_conflict(people):
    domain = people.domain()
    await seed(people, domain)
    request = new_request(people)
    await run_erasure(people, request, [ErasureIdentifier.person(domain, "Jane Doe")])
    async with people.session() as db:
        with pytest.raises(PeopleErasureError) as conflict:
            await erase(
                db,
                request_id=request,
                identifiers=[ErasureIdentifier.person(domain, "Ola Nordmann")],
                keyring=RING,
            )
    assert conflict.value.code is PeopleDbErrorCode.REQUEST_CONFLICT


async def test_an_interrupted_erasure_leaves_everything_and_a_retry_completes_it(people):
    domain = people.domain()
    await seed(people, domain)
    request = new_request(people)
    identifiers = [ErasureIdentifier.email(f"jane@{domain}")]
    async with people.session() as db:
        await register_erasure(db, request_id=request, request_ref="T-int")
        await db.commit()
        await erase(db, request_id=request, identifiers=identifiers, keyring=RING)
        await db.rollback()  # the connection dropped before commit
    status = await people.scalar(
        "SELECT status FROM sourcing.people_erasure_requests WHERE id = :r", r=request
    )
    assert status == "received"
    assert (await people.counts(domain))["persons"] == 2
    assert (
        await people.scalar(
            "SELECT count(*) FROM sourcing.people_suppressions WHERE erasure_request_id = :r",
            r=request,
        )
        == 0
    )
    async with people.session() as db:
        result = await erase(db, request_id=request, identifiers=identifiers, keyring=RING)
        await db.commit()
    assert result.persons_deleted == 1 and not result.replayed


async def test_erase_refuses_when_a_derived_identifier_is_missing(people):
    """Calling the function directly with only the supplied key (no derived
    ones): the person has an email and a profile that would stay
    collectable, so nothing happens."""
    domain = people.domain()
    await seed(people, domain)
    request = new_request(people)
    async with people.session() as db:
        await register_erasure(db, request_id=request, request_ref="T-der")
        identifier = ErasureIdentifier.person(domain, "Jane Doe")
        with pytest.raises(DBAPIError) as refused:
            await db.execute(
                _ERASE,
                {
                    "request_id": request,
                    "origin": "erasure_request",
                    "kinds": ["person"],
                    "domains": [identifier.db_domain],
                    "values": [identifier.db_value],
                    "hmacs": [RING.mac(identifier.kind, identifier.hmac_fields, version=2)],
                    "versions": [2],
                    "subjects": [uuid.uuid4()],
                    "derived": [False],
                },
            )
        assert refused.value.orig.sqlstate == "PE002"
        assert domain not in str(refused.value.orig) and "jane" not in str(refused.value.orig)
        await db.rollback()
    assert (await people.counts(domain))["persons"] == 2


async def test_preview_returns_every_identifier_of_a_matched_person(people):
    domain = people.domain()
    await seed(people, domain)
    async with people.session() as db:
        derived = await preview_erasure(db, [ErasureIdentifier.email(f"jane@{domain}")])
    (found,) = derived.values()
    assert sorted(item.kind.value for item in found) == ["email", "person", "profile"]


async def test_person_erasure_is_domain_scoped_any_domain_is_not(people):
    first, second = people.domain(), people.domain()
    for domain in (first, second):
        await people.ingest(domain, [Card("Jane Doe", "CEO")])
    await run_erasure(people, new_request(people), [ErasureIdentifier.person(first, "Jane Doe")])
    assert (await people.counts(first))["persons"] == 0
    assert (await people.counts(second))["persons"] == 1
    third = people.domain()
    await people.ingest(third, [Card("Jane Doe", "CEO")])
    result = await run_erasure(
        people, new_request(people), [ErasureIdentifier.person_any_domain("Jane Doe")]
    )
    assert result.persons_deleted >= 2
    for domain in (second, third):
        assert (await people.counts(domain))["persons"] == 0


async def test_domain_opt_out_removes_the_domain_and_stops_collection(people):
    domain = people.domain()
    await seed(people, domain)
    result = await run_erasure(
        people,
        new_request(people),
        [ErasureIdentifier.domain(domain)],
        origin=SuppressionOrigin.DOMAIN_OPT_OUT,
    )
    assert result.persons_deleted == 2 and result.pages_deleted == 2
    counts = await people.counts(domain)
    assert counts["persons"] == counts["channels"] == counts["pages"] == counts["revisions"] == 0
    again = await people.ingest(domain, [Card("Jane Doe", "CEO")])
    assert again.domain_suppressed


async def test_opt_out_without_any_data_still_records_and_suppresses(people):
    domain = people.domain()
    request = new_request(people)
    result = await run_erasure(
        people,
        request,
        [ErasureIdentifier.email(f"nobody@{domain}")],
        origin=SuppressionOrigin.OPT_OUT,
    )
    assert result.persons_deleted == 0 and result.suppressions_added == 1
    status = await people.scalar(
        "SELECT status FROM sourcing.people_erasure_requests WHERE id = :r", r=request
    )
    assert status == "completed"


async def test_company_inbox_can_be_erased_by_email(people):
    domain = people.domain()
    await seed(people, domain)
    result = await run_erasure(
        people, new_request(people), [ErasureIdentifier.email(f"press@{domain}")]
    )
    assert result.channels_deleted == 1 and result.persons_deleted == 0
    again = await people.ingest(
        domain, [Card("Ola Nordmann", "CTO")], company_emails=(f"press@{domain}",)
    )
    assert again.company_channels_dropped == 1


async def test_erasure_rows_are_append_only(people):
    request = new_request(people)
    await run_erasure(people, request, [ErasureIdentifier.email("a@b.test")])
    for statement in (
        "UPDATE sourcing.people_erasure_requests SET status = 'received', completed_at = NULL "
        "WHERE id = :r",
        "UPDATE sourcing.people_erasure_requests SET persons_deleted = 99 WHERE id = :r",
        "UPDATE sourcing.people_suppressions SET key_version = 9 WHERE erasure_request_id = :r",
    ):
        with pytest.raises(DBAPIError) as refused:
            async with people.engine.connect() as connection:
                await connection.execute(text(statement), {"r": request})
        assert refused.value.orig.sqlstate == "55000"


async def test_identifier_constructors_refuse_without_echoing():
    for build in (
        lambda: ErasureIdentifier.email("zq9 not an address"),
        lambda: ErasureIdentifier.profile("https://facebook.com/zq9"),
        lambda: ErasureIdentifier.domain("zq9 not a domain"),
    ):
        with pytest.raises(ValueError) as refused:
            build()
        assert "zq9" not in str(refused.value)
