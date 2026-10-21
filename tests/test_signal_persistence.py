"""Signal persistence against real Postgres, inside one rolled-back
transaction per test (db_session): deduplication, revisions and evidence,
lifecycle and audit, removal, fencing, run claims, and the database-level
provenance and history guarantees. Concurrency and real commits are in
test_signal_concurrency.py."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db import signal_ingest as ingest_db
from app.db import signal_lease as lease_db
from app.db import signal_lifecycle as lifecycle_db
from app.db import signal_run as run_db
from app.domain.signal_batch import CompanyIdentity, SignalApplyStatus
from app.domain.signal_lifecycle import InvalidationReason
from app.domain.signal_outcomes import (
    CollectionStatus,
    CollectionVerdict,
    ProviderOutcome,
    RunErrorCode,
    SignalPersistErrorCode,
)
from app.domain.signals import ClaimRole, SignalFailureCode, SignalType, SourceKind
from tests.signal_db_helpers import (
    FP,
    LEASE,
    ago,
    batch,
    claim,
    counts,
    expire_lease,
    fresh_domain,
    gone,
    item,
    leased,
    new_run,
    observed,
    rows,
)


async def apply(db, lease, the_batch, **kwargs):
    return await ingest_db.apply_signal_batch(db, lease=lease, batch=the_batch, **kwargs)


async def signal_rows(db, domain):
    return await rows(
        db,
        "SELECT id, signal_type, claim_role, lifecycle_status, invalidation_reason, title, "
        "last_observed_at, first_observed_at, independent_verification, claim_source, "
        "evidence_check, current_revision_id FROM sourcing.company_signals "
        "WHERE domain = :d ORDER BY signal_type, claim_role",
        d=domain,
    )


async def events(db, domain):
    return await rows(
        db,
        "SELECT e.event_kind, e.from_status, e.to_status, e.reason, e.actor "
        "FROM sourcing.signal_status_events e JOIN sourcing.company_signals s "
        "ON s.id = e.signal_id WHERE s.domain = :d ORDER BY e.observed_at",
        d=domain,
    )


@pytest.fixture
def domain():
    return fresh_domain()


# --- first application and exact deduplication -----------------------------------


async def test_first_batch_writes_one_of_everything(db_session, domain):
    lease = await leased(db_session, domain)
    page = item(domain)
    report = await apply(db_session, lease, batch(domain, observed(page, claim(page, domain))))

    assert report.status is SignalApplyStatus.APPLIED
    assert (report.signals_created, report.revisions_created, report.evidence_added) == (1, 1, 1)
    assert await counts(db_session, domain) == {
        "items": 1,
        "revisions": 1,
        "signals": 1,
        "evidence": 1,
        "events": 1,
        "absences": 0,
        "attempts": 1,
    }
    (signal,) = await signal_rows(db_session, domain)
    assert signal.lifecycle_status == "active"
    assert signal.independent_verification == "unverified"
    assert (signal.claim_source, signal.evidence_check) == (
        "company_statement",
        "excerpt_in_fetched_page",
    )
    assert await events(db_session, domain) == [("claim_observed", None, "active", None, "system")]


async def test_redelivering_the_same_batch_is_a_no_op(db_session, domain):
    lease = await leased(db_session, domain)
    page = item(domain)
    the_batch = batch(domain, observed(page, claim(page, domain)))
    await apply(db_session, lease, the_batch)
    before = await counts(db_session, domain)

    again = await apply(db_session, lease, the_batch)

    assert again.status is SignalApplyStatus.ALREADY_APPLIED
    assert await counts(db_session, domain) == before


async def test_an_older_identity_delivered_late_never_replaces_a_newer_one(db_session, domain):
    async def deliver(name: str, hours: float) -> None:
        # Each delivery is a separate run, as in production.
        lease = await leased(db_session, domain)
        identity = CompanyIdentity(site=domain, names=(name,), observed_at=ago(hours))
        report = await apply(
            db_session, lease, batch(domain, company_identity=identity), release_lease=True
        )
        assert report.status is SignalApplyStatus.APPLIED

    async def stored():
        (state,) = await rows(
            db_session,
            "SELECT company_names, identity_observed_at FROM sourcing.signal_collection_states "
            "WHERE domain = :d AND provider = 'first_party'",
            d=domain,
        )
        return state

    await deliver("Acme New", 1)
    newest = await stored()
    await deliver("Acme Old", 5)  # observed earlier, committed later
    assert await stored() == newest and newest.company_names == ["Acme New"]
    await deliver("Acme Newer", 0.5)
    assert (await stored()).company_names == ["Acme Newer"]


async def test_a_redelivery_after_the_lease_was_released_is_already_applied(db_session, domain):
    """The production path releases the lease with the batch; replaying the
    same batch is still idempotent success, not lease_lost."""
    lease = await leased(db_session, domain)
    page = item(domain)
    the_batch = batch(domain, observed(page, claim(page, domain)))
    await apply(db_session, lease, the_batch, release_lease=True)
    report = await apply(db_session, lease, the_batch, release_lease=True)
    assert report.status is SignalApplyStatus.ALREADY_APPLIED
    assert (await counts(db_session, domain))["attempts"] == 1


async def test_a_stale_incarnation_of_a_run_cannot_take_its_successors_lease(db_session, domain):
    run_id = await new_run(db_session, domain)
    first = await run_db.claim_run(db_session, run_id=run_id, ttl=timedelta(minutes=10))
    assert first is not None
    await db_session.execute(
        text(
            "UPDATE sourcing.signal_runs SET claim_expires_at = clock_timestamp() "
            "- interval '1 second' WHERE id = :i"
        ),
        {"i": run_id},
    )
    second = await run_db.claim_run(db_session, run_id=run_id, ttl=timedelta(minutes=10))
    assert second is not None and second.attempt == 2

    current = await lease_db.acquire_lease(
        db_session, domain=domain, provider=FP, run_id=run_id, duration=LEASE, run_attempt=2
    )
    assert current.lease is not None
    stale = await lease_db.acquire_lease(
        db_session, domain=domain, provider=FP, run_id=run_id, duration=LEASE, run_attempt=1
    )
    assert stale.lease is None
    # The current incarnation's lease is untouched and still writes.
    page = item(domain)
    report = await apply(
        db_session, current.lease, batch(domain, observed(page, claim(page, domain)))
    )
    assert report.status is SignalApplyStatus.APPLIED


async def test_a_later_run_seeing_the_same_claim_adds_no_signal_or_evidence(db_session, domain):
    first = await leased(db_session, domain)
    page = item(domain)
    await apply(
        db_session, first, batch(domain, observed(page, claim(page, domain))), release_lease=True
    )
    second = await leased(db_session, domain)
    later = item(domain, at=ago(1))  # same URL and content, observed later
    report = await apply(db_session, second, batch(domain, observed(later, claim(later, domain))))

    assert (report.signals_created, report.signals_reobserved, report.evidence_added) == (0, 1, 0)
    assert report.revisions_created == 0
    totals = await counts(db_session, domain)
    assert (totals["signals"], totals["evidence"], totals["revisions"], totals["attempts"]) == (
        1,
        1,
        1,
        2,
    )
    (signal,) = await signal_rows(db_session, domain)
    assert signal.last_observed_at > signal.first_observed_at


async def test_several_claims_in_one_item_are_separate_signals(db_session, domain):
    lease = await leased(db_session, domain)
    page = item(domain, "news/leadership")
    joined = claim(
        page,
        domain,
        signal_type=SignalType.LEADERSHIP_CHANGE,
        role=ClaimRole.JOINED,
        subject="Jane Doe",
        excerpts=("Jane Doe joins as CTO",),
    )
    departed = claim(
        page,
        domain,
        signal_type=SignalType.LEADERSHIP_CHANGE,
        role=ClaimRole.DEPARTED,
        subject="Bo Li",
        excerpts=("Bo Li is stepping down as CFO",),
    )
    funding = claim(page, domain)
    await apply(db_session, lease, batch(domain, observed(page, joined, departed, funding)))

    totals = await counts(db_session, domain)
    assert (totals["items"], totals["revisions"], totals["signals"], totals["evidence"]) == (
        1,
        1,
        3,
        3,
    )


async def test_a_feed_entry_and_its_page_are_one_source_item_with_two_revisions(db_session, domain):
    lease = await leased(db_session, domain)
    entry = item(domain, kind=SourceKind.FEED_ITEM, revision="feed", at=ago(5))
    page = item(domain, kind=SourceKind.WEB_PAGE, revision="page", at=ago(4))
    await apply(
        db_session, lease, batch(domain, observed(entry, claim(entry, domain))), release_lease=True
    )
    second = await leased(db_session, domain)
    await apply(db_session, second, batch(domain, observed(page, claim(page, domain))))

    totals = await counts(db_session, domain)
    assert (totals["items"], totals["revisions"], totals["signals"], totals["evidence"]) == (
        1,
        2,
        1,
        2,
    )


async def test_the_same_event_from_two_urls_is_two_signals(db_session, domain):
    """Cross-source event merging is deliberately not done."""
    lease = await leased(db_session, domain)
    a, b = item(domain, "news/series-b"), item(domain, "press/series-b-announcement")
    await apply(
        db_session,
        lease,
        batch(domain, observed(a, claim(a, domain)), observed(b, claim(b, domain))),
    )
    assert (await counts(db_session, domain))["signals"] == 2


# --- revisions -----------------------------------------------------------------------


async def test_a_new_revision_is_added_and_the_old_one_kept(db_session, domain):
    first = await leased(db_session, domain)
    v1 = item(domain, revision="v1", at=ago(5), title="Acme raises $40M")
    await apply(
        db_session, first, batch(domain, observed(v1, claim(v1, domain))), release_lease=True
    )
    second = await leased(db_session, domain)
    v2 = item(domain, revision="v2", at=ago(1), title="Acme raises $45M")
    await apply(
        db_session, second, batch(domain, observed(v2, claim(v2, domain, title="Acme raises $45M")))
    )

    revisions = await rows(
        db_session,
        "SELECT r.title FROM sourcing.signal_source_revisions r "
        "JOIN sourcing.signal_source_items i "
        "ON i.id = r.source_item_id WHERE i.normalized_url LIKE :like ORDER BY r.first_observed_at",
        like=f"https://{domain}/%",
    )
    assert [r.title for r in revisions] == ["Acme raises $40M", "Acme raises $45M"]
    (head,) = await rows(
        db_session,
        "SELECT current_revision_hash FROM sourcing.signal_source_items "
        "WHERE normalized_url LIKE :l",
        l=f"https://{domain}/%",
    )
    assert head.current_revision_hash == v2.revision_hash
    (signal,) = await signal_rows(db_session, domain)
    assert signal.title == "Acme raises $45M"


async def test_a_late_older_observation_adds_history_but_not_head_state(db_session, domain):
    newest = await leased(db_session, domain)
    v2 = item(domain, revision="v2", at=ago(1), title="Acme raises $45M")
    await apply(
        db_session,
        newest,
        batch(domain, observed(v2, claim(v2, domain, title="Acme raises $45M"))),
        release_lease=True,
    )
    late = await leased(db_session, domain)
    v1 = item(domain, revision="v1", at=ago(5))
    await apply(db_session, late, batch(domain, observed(v1, claim(v1, domain))))

    (signal,) = await signal_rows(db_session, domain)
    assert signal.title == "Acme raises $45M"
    (head,) = await rows(
        db_session,
        "SELECT current_revision_hash, first_observed_at FROM sourcing.signal_source_items "
        "WHERE normalized_url LIKE :l",
        l=f"https://{domain}/%",
    )
    assert head.current_revision_hash == v2.revision_hash
    totals = await counts(db_session, domain)
    assert (totals["revisions"], totals["evidence"]) == (2, 2)


async def test_a_known_revision_hash_keeps_its_first_content(db_session, domain):
    """A parser change producing a different title from the same content does
    not create a second, contradictory revision."""
    first = await leased(db_session, domain)
    v1 = item(domain, at=ago(5), title="Acme raises $40M")
    await apply(db_session, first, batch(domain, observed(v1)), release_lease=True)
    second = await leased(db_session, domain)
    same_hash = item(domain, at=ago(1), title="Acme Raises $40 Million")
    report = await apply(db_session, second, batch(domain, observed(same_hash)))

    assert report.revisions_created == 0
    (revision,) = await rows(
        db_session,
        "SELECT r.title, r.first_observed_at < r.last_observed_at AS widened "
        "FROM sourcing.signal_source_revisions r JOIN sourcing.signal_source_items i "
        "ON i.id = r.source_item_id WHERE i.normalized_url LIKE :l",
        l=f"https://{domain}/%",
    )
    assert revision.title == "Acme raises $40M"
    assert revision.widened is True


# --- history guards (triggers) and integrity (constraints) -------------------------


async def _seed(db, domain):
    lease = await leased(db, domain)
    page = item(domain)
    await apply(db, lease, batch(domain, observed(page, claim(page, domain))))
    return page


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE sourcing.signal_source_revisions SET title = 'edited' "
        "WHERE source_item_id IN {items}",
        "DELETE FROM sourcing.signal_source_revisions WHERE source_item_id IN {items}",
        "UPDATE sourcing.signal_evidence SET excerpt = 'rewritten' WHERE source_item_id IN {items}",
        "DELETE FROM sourcing.signal_evidence WHERE source_item_id IN {items}",
        "UPDATE sourcing.signal_status_events "
        "SET reason = 'manual_review', to_status = 'invalidated' "
        "WHERE signal_id IN {signals}",
        "DELETE FROM sourcing.signal_status_events WHERE signal_id IN {signals}",
        "UPDATE sourcing.signal_provider_attempts SET outcome = 'failed', failure_code = 'timeout' "
        "WHERE domain = :d",
        "DELETE FROM sourcing.signal_provider_attempts WHERE domain = :d",
    ],
)
async def test_history_rows_cannot_be_edited_or_deleted(db_session, domain, statement):
    await _seed(db_session, domain)
    sql = statement.format(
        items="(SELECT id FROM sourcing.signal_source_items WHERE normalized_url LIKE :l)",
        signals="(SELECT id FROM sourcing.company_signals WHERE domain = :d)",
    )
    with pytest.raises(DBAPIError, match="history|immutable|cleared"):
        async with db_session.begin_nested():
            await db_session.execute(text(sql), {"d": domain, "l": f"https://{domain}/%"})


async def test_signals_and_items_cannot_be_deleted(db_session, domain):
    await _seed(db_session, domain)
    for sql in (
        "DELETE FROM sourcing.company_signals WHERE domain = :d",
        "DELETE FROM sourcing.signal_source_items WHERE normalized_url LIKE :l",
    ):
        with pytest.raises(DBAPIError):
            async with db_session.begin_nested():
                await db_session.execute(text(sql), {"d": domain, "l": f"https://{domain}/%"})


async def test_evidence_text_can_be_purged_keeping_its_hash(db_session, domain):
    await _seed(db_session, domain)
    await db_session.execute(
        text(
            "UPDATE sourcing.signal_evidence "
            "SET excerpt = NULL, excerpt_purged_at = clock_timestamp() "
            "WHERE source_item_id IN (SELECT id FROM sourcing.signal_source_items "
            "WHERE normalized_url LIKE :l)"
        ),
        {"l": f"https://{domain}/%"},
    )
    (row,) = await rows(
        db_session,
        "SELECT e.excerpt, e.excerpt_sha256 FROM sourcing.signal_evidence e "
        "JOIN sourcing.company_signals s ON s.id = e.signal_id WHERE s.domain = :d",
        d=domain,
    )
    assert row.excerpt is None and len(row.excerpt_sha256) == 64


async def test_a_privileged_replica_session_is_the_only_way_to_delete_history(db_session, domain):
    await _seed(db_session, domain)
    async with db_session.begin_nested():
        await db_session.execute(text("SET LOCAL session_replication_role = replica"))
        await db_session.execute(
            text(
                "DELETE FROM sourcing.signal_status_events WHERE signal_id IN "
                "(SELECT id FROM sourcing.company_signals WHERE domain = :d)"
            ),
            {"d": domain},
        )
        await db_session.execute(text("SET LOCAL session_replication_role = origin"))
    assert (await counts(db_session, domain))["events"] == 0


async def test_evidence_cannot_point_at_another_items_revision(db_session, domain):
    await _seed(db_session, domain)
    other = item(domain, "news/other")
    await expire_lease(db_session, domain)
    second = await leased(db_session, domain)
    await apply(db_session, second, batch(domain, observed(other)))
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.execute(
                text(
                    "INSERT INTO sourcing.signal_evidence (signal_id, source_item_id, revision_id, "
                    "kind, excerpt, excerpt_sha256, matched_rule, observed_at) "
                    "SELECT s.id, s.source_item_id, r.id, 'body_text', 'x', repeat('a', 64), 'r', "
                    "clock_timestamp() FROM sourcing.company_signals s, "
                    "sourcing.signal_source_revisions r JOIN sourcing.signal_source_items i "
                    "ON i.id = r.source_item_id WHERE s.domain = :d AND i.normalized_url = :u"
                ),
                {"d": domain, "u": other.normalized_url},
            )


@pytest.mark.parametrize(
    ("assignment", "error"),
    [
        ("independent_verification = 'corroborated'", IntegrityError),
        ("claim_source = 'third_party_report'", IntegrityError),
        ("participant_basis = 'not_established'", IntegrityError),
        ("publisher_relation = 'third_party', claim_source = 'third_party_report'", IntegrityError),
        # A fixed column since Stage 6: the head guard refuses before the
        # role CHECK is evaluated (both still apply).
        ("claim_role = 'joined'", DBAPIError),
        ("lifecycle_status = 'invalidated'", IntegrityError),
        ("event_date = current_date", IntegrityError),
    ],
)
async def test_provenance_invariants_hold_in_the_database(db_session, domain, assignment, error):
    await _seed(db_session, domain)
    with pytest.raises(error):
        async with db_session.begin_nested():
            await db_session.execute(
                text(f"UPDATE sourcing.company_signals SET {assignment} WHERE domain = :d"),
                {"d": domain},
            )


# --- lifecycle ----------------------------------------------------------------------------


async def _two_revisions(db, domain, *, second_has_claim: bool, complete: bool = True, **kwargs):
    first = await leased(db, domain)
    v1 = item(domain, revision="v1", at=ago(5))
    await apply(db, first, batch(domain, observed(v1, claim(v1, domain))), release_lease=True)
    second = await leased(db, domain)
    v2 = item(domain, revision="v2", at=ago(1))
    claims = (claim(v2, domain),) if second_has_claim else ()
    return await apply(
        db,
        second,
        batch(domain, observed(v2, *claims, complete=complete), **kwargs),
        release_lease=True,
    )


async def test_a_revision_without_the_claim_invalidates_it_with_an_audit_row(db_session, domain):
    report = await _two_revisions(db_session, domain, second_has_claim=False)
    assert report.signals_invalidated == 1
    (signal,) = await signal_rows(db_session, domain)
    assert (signal.lifecycle_status, signal.invalidation_reason) == (
        "invalidated",
        "claim_absent_from_revision",
    )
    assert await events(db_session, domain) == [
        ("claim_observed", None, "active", None, "system"),
        (
            "claim_absent_from_revision",
            "active",
            "invalidated",
            "claim_absent_from_revision",
            "system",
        ),
    ]


async def test_incomplete_classification_never_invalidates(db_session, domain):
    report = await _two_revisions(db_session, domain, second_has_claim=False, complete=False)
    assert report.signals_invalidated == 0
    assert (await signal_rows(db_session, domain))[0].lifecycle_status == "active"


async def test_a_classifier_change_never_invalidates(db_session, domain):
    report = await _two_revisions(
        db_session, domain, second_has_claim=False, classifier_version="v-next"
    )
    assert report.signals_invalidated == 0


async def test_a_revision_that_is_evidence_for_a_claim_is_never_its_absence(db_session, domain):
    first = await leased(db_session, domain)
    v1 = item(domain, at=ago(5))
    await apply(
        db_session, first, batch(domain, observed(v1, claim(v1, domain))), release_lease=True
    )
    second = await leased(db_session, domain)
    same = item(domain, at=ago(1))  # same revision hash, claim (somehow) not produced
    report = await apply(db_session, second, batch(domain, observed(same)))
    assert report.signals_invalidated == 0


async def test_the_claim_returning_reactivates_with_full_history(db_session, domain):
    await _two_revisions(db_session, domain, second_has_claim=False)
    third = await leased(db_session, domain)
    v3 = item(domain, revision="v3", at=ago(0.5))
    report = await apply(db_session, third, batch(domain, observed(v3, claim(v3, domain))))
    assert report.signals_reactivated == 1
    assert [e.to_status for e in await events(db_session, domain)] == [
        "active",
        "invalidated",
        "active",
    ]


async def test_an_older_revision_without_the_claim_cannot_invalidate_a_newer_sighting(
    db_session, domain
):
    newest = await leased(db_session, domain)
    v3 = item(domain, revision="v3", at=ago(1))
    await apply(
        db_session, newest, batch(domain, observed(v3, claim(v3, domain))), release_lease=True
    )
    late = await leased(db_session, domain)
    v2 = item(domain, revision="v2", at=ago(3))  # older, lacks the claim
    report = await apply(db_session, late, batch(domain, observed(v2)))
    assert report.signals_invalidated == 0
    assert (await signal_rows(db_session, domain))[0].lifecycle_status == "active"


async def test_replaying_an_old_batch_under_a_new_lease_changes_no_lifecycle(db_session, domain):
    await _two_revisions(db_session, domain, second_has_claim=False)
    before = await events(db_session, domain)
    replay = await leased(db_session, domain)
    v1 = item(domain, revision="v1", at=ago(5))  # the original observation, delivered again
    report = await apply(db_session, replay, batch(domain, observed(v1, claim(v1, domain))))
    assert (report.signals_reactivated, report.signals_invalidated) == (0, 0)
    assert await events(db_session, domain) == before


async def test_manual_invalidation_sticks_until_a_person_reverses_it(db_session, domain):
    await _seed(db_session, domain)
    (signal,) = await signal_rows(db_session, domain)
    assert await lifecycle_db.invalidate_signal(db_session, signal_id=signal.id) is not None
    assert await lifecycle_db.invalidate_signal(db_session, signal_id=signal.id) is None

    await expire_lease(db_session, domain)
    again = await leased(db_session, domain)
    fresh = item(domain, revision="v9", at=ago(0.1))
    report = await apply(db_session, again, batch(domain, observed(fresh, claim(fresh, domain))))
    assert report.signals_reactivated == 0
    (after,) = await signal_rows(db_session, domain)
    assert after.invalidation_reason == InvalidationReason.MANUAL_REVIEW.value

    assert await lifecycle_db.reactivate_signal(db_session, signal_id=signal.id) is not None
    assert [(e.event_kind, e.actor) for e in await events(db_session, domain)] == [
        ("claim_observed", "system"),
        ("manual_invalidation", "manual"),
        ("manual_reactivation", "manual"),
    ]


async def test_manual_action_on_a_missing_signal_is_an_error(db_session):
    import uuid

    with pytest.raises(LookupError):
        await lifecycle_db.invalidate_signal(db_session, signal_id=uuid.uuid4())


# --- removal --------------------------------------------------------------------------------


async def _apply_gone(db, domain, at, **kwargs):
    lease = await leased(db, domain)
    report = await apply(
        db, lease, batch(domain, gone_=(gone(domain, at=at, **kwargs),)), release_lease=True
    )
    return report


async def test_removal_needs_two_spaced_gone_responses_after_the_last_sighting(db_session, domain):
    first = await leased(db_session, domain)
    page = item(domain, at=ago(60))
    await apply(
        db_session, first, batch(domain, observed(page, claim(page, domain))), release_lease=True
    )

    one = await _apply_gone(db_session, domain, ago(40))
    assert (one.absences_recorded, one.sources_removed) == (1, 0)
    two = await _apply_gone(db_session, domain, ago(10))
    assert (two.sources_removed, two.signals_invalidated) == (1, 1)
    (signal,) = await signal_rows(db_session, domain)
    assert signal.invalidation_reason == "source_removed"


async def test_gone_responses_too_close_together_do_not_remove(db_session, domain):
    first = await leased(db_session, domain)
    page = item(domain, at=ago(60))
    await apply(
        db_session, first, batch(domain, observed(page, claim(page, domain))), release_lease=True
    )
    await _apply_gone(db_session, domain, ago(20))
    report = await _apply_gone(db_session, domain, ago(10))
    assert report.sources_removed == 0


async def test_gone_for_an_unknown_url_records_nothing(db_session, domain):
    report = await _apply_gone(db_session, domain, ago(1))
    assert report.absences_recorded == 0


async def test_a_removed_source_that_reappears_is_restored(db_session, domain):
    first = await leased(db_session, domain)
    page = item(domain, at=ago(60))
    await apply(
        db_session, first, batch(domain, observed(page, claim(page, domain))), release_lease=True
    )
    await _apply_gone(db_session, domain, ago(40))
    await _apply_gone(db_session, domain, ago(10))
    back = await leased(db_session, domain)
    returned = item(domain, revision="v2", at=ago(1))
    report = await apply(
        db_session, back, batch(domain, observed(returned, claim(returned, domain)))
    )
    assert report.signals_reactivated == 1
    (state,) = await rows(
        db_session,
        "SELECT removed_at FROM sourcing.signal_source_items WHERE normalized_url LIKE :l",
        l=f"https://{domain}/%",
    )
    assert state.removed_at is None


# --- leases and fencing ------------------------------------------------------------------------


async def test_a_second_run_cannot_take_a_live_lease(db_session, domain):
    holder = await leased(db_session, domain)
    other = await new_run(db_session, domain)
    acquired = await lease_db.acquire_lease(
        db_session, domain=domain, provider=FP, run_id=other, duration=LEASE
    )
    assert acquired.lease is None
    assert acquired.holder_run_id == holder.run_id


async def test_a_superseded_holder_writes_nothing(db_session, domain):
    stale = await leased(db_session, domain)
    await expire_lease(db_session, domain)
    fresh = await leased(db_session, domain)
    assert fresh.epoch == stale.epoch + 1

    page = item(domain)
    with pytest.raises(lease_db.LeaseLostError) as lost:
        await apply(db_session, stale, batch(domain, observed(page, claim(page, domain))))
    assert lost.value.reason is lease_db.LeaseLostReason.SUPERSEDED
    assert (await counts(db_session, domain))["signals"] == 0
    with pytest.raises(lease_db.LeaseLostError):
        await lease_db.renew_lease(db_session, lease=stale, duration=LEASE)
    assert await lease_db.release_lease(db_session, lease=stale) is False


async def test_an_expired_holder_is_refused_even_before_a_takeover(db_session, domain):
    lease = await leased(db_session, domain)
    await expire_lease(db_session, domain)
    with pytest.raises(lease_db.LeaseLostError) as lost:
        await apply(db_session, lease, batch(domain, observed(item(domain))))
    assert lost.value.reason is lease_db.LeaseLostReason.EXPIRED
    with pytest.raises(lease_db.LeaseLostError):
        await lease_db.renew_lease(db_session, lease=lease, duration=LEASE)


async def test_reacquiring_as_the_same_run_fences_its_older_incarnation(db_session, domain):
    old = await leased(db_session, domain)
    acquired = await lease_db.acquire_lease(
        db_session, domain=domain, provider=FP, run_id=old.run_id, duration=LEASE
    )
    assert acquired.lease is not None and acquired.lease.epoch == old.epoch + 1
    with pytest.raises(lease_db.LeaseLostError):
        await apply(db_session, old, batch(domain, observed(item(domain))))


async def test_renewal_extends_and_release_frees_the_lease(db_session, domain):
    lease = await leased(db_session, domain, duration=timedelta(minutes=1))
    renewed = await lease_db.renew_lease(db_session, lease=lease, duration=timedelta(minutes=10))
    assert renewed.expires_at > lease.expires_at
    assert await lease_db.release_lease(db_session, lease=renewed) is True
    other = await new_run(db_session, domain)
    acquired = await lease_db.acquire_lease(
        db_session, domain=domain, provider=FP, run_id=other, duration=LEASE
    )
    assert acquired.lease is not None


async def test_a_batch_for_another_pair_is_rejected(db_session, domain):
    lease = await leased(db_session, domain)
    with pytest.raises(ValueError):
        await apply(db_session, lease, batch(fresh_domain()))


async def test_lease_loss_has_its_own_sanitized_code():
    code, sqlstate = ingest_db.classify_signal_persist_error(
        lease_db.LeaseLostError(lease_db.LeaseLostReason.EXPIRED)
    )
    assert (code, sqlstate) == (SignalPersistErrorCode.LEASE_LOST, None)


# --- attempts and collection state ---------------------------------------------------------


async def test_failed_attempts_are_recorded_without_touching_usable_state(db_session, domain):
    good = await leased(db_session, domain)
    await apply(db_session, good, batch(domain, observed(item(domain))), release_lease=True)
    bad = await leased(db_session, domain)
    await apply(
        db_session,
        bad,
        batch(domain, outcome=ProviderOutcome.FAILED, failure_code=SignalFailureCode.TIMEOUT),
        release_lease=True,
    )
    (state,) = await rows(
        db_session,
        "SELECT last_attempt_outcome, last_failure_code, consecutive_failures, last_usable_at, "
        "last_complete_at, lease_expires_at <= clock_timestamp() AS released "
        "FROM sourcing.signal_collection_states WHERE domain = :d",
        d=domain,
    )
    assert (state.last_attempt_outcome, state.last_failure_code) == ("failed", "timeout")
    assert state.consecutive_failures == 1
    assert state.last_usable_at is not None and state.last_complete_at is not None
    assert state.released is True
    assert (await counts(db_session, domain))["attempts"] == 2


async def test_partial_collection_is_usable_but_not_complete(db_session, domain):
    lease = await leased(db_session, domain)
    await apply(
        db_session,
        lease,
        batch(
            domain,
            observed(item(domain)),
            outcome=ProviderOutcome.PARTIAL,
            failure_code=SignalFailureCode.BUDGET_EXHAUSTED,
        ),
    )
    (state,) = await rows(
        db_session,
        "SELECT last_usable_at, last_complete_at FROM sourcing.signal_collection_states "
        "WHERE domain = :d",
        d=domain,
    )
    assert state.last_usable_at is not None and state.last_complete_at is None


# --- runs ------------------------------------------------------------------------------------


async def test_run_creation_is_idempotent_on_request_id(db_session, domain):
    first, created = await run_db.create_or_get_existing(
        db_session, request_id="r-" + domain, domain=domain
    )
    again, created_again = await run_db.create_or_get_existing(
        db_session, request_id="r-" + domain, domain="other.com"
    )
    assert (created, created_again) == (True, False)
    assert again.id == first.id and again.domain == domain


async def test_a_run_is_claimed_once_and_recovered_after_its_claim_expires(db_session, domain):
    run_id = await new_run(db_session, domain)
    claim_1 = await run_db.claim_run(db_session, run_id=run_id, ttl=LEASE)
    assert claim_1 is not None and claim_1.attempt == 1
    assert await run_db.claim_run(db_session, run_id=run_id, ttl=LEASE) is None

    await db_session.execute(
        text(
            "UPDATE sourcing.signal_runs SET claim_expires_at = clock_timestamp() - interval '1s' "
            "WHERE id = :i"
        ),
        {"i": run_id},
    )
    claim_2 = await run_db.claim_run(db_session, run_id=run_id, ttl=LEASE)
    assert claim_2 is not None and claim_2.attempt == 2

    ok = CollectionVerdict(CollectionStatus.OK)
    with pytest.raises(run_db.RunClaimLostError):
        await run_db.finish_run(db_session, claim=claim_1, verdict=ok, summary=None)
    with pytest.raises(run_db.RunClaimLostError):
        await run_db.renew_claim(db_session, claim=claim_1, ttl=LEASE)
    await run_db.finish_run(db_session, claim=claim_2, verdict=ok, summary={"providers": []})
    run = await run_db.get_by_id(db_session, run_id=run_id)
    assert run is not None and (run.status, run.collection_status) == ("completed", "ok")
    assert await run_db.claim_run(db_session, run_id=run_id, ttl=LEASE) is None


async def test_a_failed_verdict_fails_the_run_with_a_generic_message(db_session, domain):
    run_id = await new_run(db_session, domain)
    claim_ = await run_db.claim_run(db_session, run_id=run_id, ttl=LEASE)
    assert claim_ is not None
    verdict = CollectionVerdict(CollectionStatus.FAILED, RunErrorCode.COLLECTION_FAILED)
    await run_db.finish_run(db_session, claim=claim_, verdict=verdict, summary=None)
    run = await run_db.get_by_id(db_session, run_id=run_id)
    assert run is not None
    assert (run.status, run.error_code) == ("failed", "collection_failed")
    assert run.error_message == "Signal collection failed for every enabled provider."


async def test_dispatch_failure_only_fails_a_pending_run(db_session, domain):
    pending = await new_run(db_session, domain)
    assert await run_db.mark_dispatch_failed(db_session, run_id=pending) is True
    claimed = await new_run(db_session, domain)
    await run_db.claim_run(db_session, run_id=claimed, ttl=LEASE)
    assert await run_db.mark_dispatch_failed(db_session, run_id=claimed) is False


async def test_a_worker_clock_running_ahead_is_clamped_to_the_database_clock(db_session, domain):
    from datetime import UTC, datetime

    lease = await leased(db_session, domain)
    future = item(domain, at=datetime.now(UTC) + timedelta(hours=3))
    await apply(db_session, lease, batch(domain, observed(future, claim(future, domain))))
    (row,) = await rows(
        db_session,
        "SELECT s.last_observed_at <= clock_timestamp() AS clamped FROM sourcing.company_signals s "
        "WHERE s.domain = :d",
        d=domain,
    )
    assert row.clamped is True


async def test_gone_responses_older_than_the_last_sighting_do_not_count(db_session, domain):
    first = await leased(db_session, domain)
    page = item(domain, at=ago(5))
    await apply(
        db_session, first, batch(domain, observed(page, claim(page, domain))), release_lease=True
    )
    await _apply_gone(db_session, domain, ago(60))  # late report of an old outage
    report = await _apply_gone(db_session, domain, ago(30))
    assert (report.absences_recorded, report.sources_removed) == (1, 0)


async def test_one_domains_complete_classification_never_invalidates_anothers_signal(db_session):
    """An alias domain resolving to the same site shares its source items.
    Classifying an item for the alias says nothing about the other domain's
    claims from it."""
    site, alias = fresh_domain(), fresh_domain()
    page = item(site, revision="v1", at=ago(5))
    owner = await leased(db_session, site)
    await apply(db_session, owner, batch(site, observed(page, claim(page, site))))

    newer = item(site, revision="v2", at=ago(1))
    alias_lease = await leased(db_session, alias)
    alias_claim = claim(
        newer,
        alias,
        signal_type=SignalType.PARTNERSHIP,
        excerpts=("we partner with Globex",),
        company_site=site,
    )
    report = await apply(db_session, alias_lease, batch(alias, observed(newer, alias_claim)))

    assert report.signals_invalidated == 0
    (owner_signal,) = await signal_rows(db_session, site)
    assert owner_signal.lifecycle_status == "active"


async def test_a_late_absence_older_than_the_last_sighting_cannot_invalidate(db_session, domain):
    """Isolates the last-sighting rule: created at t1, seen again at t3 (no
    transition, so changed_at stays t1), then a late revision observed at t2
    lacking the claim. t2 is after the last transition but before the last
    sighting - only the last-sighting rule stops it."""
    first = await leased(db_session, domain)
    v1 = item(domain, revision="v1", at=ago(9))
    await apply(
        db_session, first, batch(domain, observed(v1, claim(v1, domain))), release_lease=True
    )
    second = await leased(db_session, domain)
    v3 = item(domain, revision="v3", at=ago(1))
    await apply(
        db_session, second, batch(domain, observed(v3, claim(v3, domain))), release_lease=True
    )
    late = await leased(db_session, domain)
    v2 = item(domain, revision="v2", at=ago(5))
    report = await apply(db_session, late, batch(domain, observed(v2)))

    assert report.signals_invalidated == 0
    assert (await signal_rows(db_session, domain))[0].lifecycle_status == "active"


# --- observation-time semantics: observed vs persisted vs revision order -------------


async def _heads(db, domain):
    (row,) = await rows(
        db,
        "SELECT i.current_revision_hash AS item_head, r.revision_hash AS signal_head, s.title, "
        "s.lifecycle_status, s.invalidation_reason FROM sourcing.company_signals s "
        "JOIN sourcing.signal_source_items i ON i.id = s.source_item_id "
        "JOIN sourcing.signal_source_revisions r ON r.id = s.current_revision_id "
        "WHERE s.domain = :d",
        d=domain,
    )
    return row


async def _deliver(db, domain, source, *claims, complete=True):
    lease = await leased(db, domain)
    return await apply(
        db, lease, batch(domain, observed(source, *claims, complete=complete)), release_lease=True
    )


async def test_an_old_observation_persisted_later_never_becomes_current(db_session, domain):
    """Persistence time is later, observation time is older: observation time
    wins. The old revision is recorded with its own window; nothing current
    moves."""
    new = item(domain, revision="new", at=ago(1), title="Acme raises $45M")
    await _deliver(db_session, domain, new, claim(new, domain, title="Acme raises $45M"))
    old = item(domain, revision="old", at=ago(6), title="Acme raises $40M")
    await _deliver(db_session, domain, old, claim(old, domain))

    heads = await _heads(db_session, domain)
    assert heads.item_head == heads.signal_head == new.revision_hash
    assert heads.title == "Acme raises $45M"
    # Keyed by revision, not ordered by recorded_at: both deliveries share this
    # test's transaction, so their now()-based recorded_at values are equal.
    windows = {
        row.revision_hash: row.last_observed_at
        for row in await rows(
            db_session,
            "SELECT r.revision_hash, r.last_observed_at FROM sourcing.signal_source_revisions r "
            "JOIN sourcing.signal_source_items i ON i.id = r.source_item_id "
            "WHERE i.normalized_url LIKE :l",
            l=f"https://{domain}/%",
        )
    }
    # Persisted last (delivered second, above), observed first.
    assert windows[old.revision_hash] < windows[new.revision_hash]


@pytest.mark.parametrize("order", ["x_first", "y_first"])
async def test_simultaneous_revisions_resolve_the_same_whatever_the_commit_order(
    db_session, domain, order
):
    at = ago(2)
    x = item(domain, revision="x", at=at, title="Acme raises $40M")
    y = item(domain, revision="y", at=at, title="Acme raises $40 million")
    pair = [(x, "Acme raises $40M"), (y, "Acme raises $40 million")]
    for source, title in pair if order == "x_first" else reversed(pair):
        await _deliver(db_session, domain, source, claim(source, domain, title=title))

    winner = max(x.revision_hash, y.revision_hash)
    heads = await _heads(db_session, domain)
    assert heads.item_head == heads.signal_head == winner


async def test_a_replay_cannot_undo_a_manual_reactivation(db_session, domain):
    v1 = item(domain, revision="v1", at=ago(6))
    await _deliver(db_session, domain, v1, claim(v1, domain))
    v2 = item(domain, revision="v2", at=ago(3))
    await _deliver(db_session, domain, v2)  # claim absent -> invalidated
    (signal,) = await signal_rows(db_session, domain)
    assert await lifecycle_db.reactivate_signal(db_session, signal_id=signal.id) is not None
    before = await events(db_session, domain)

    await _deliver(db_session, domain, v2)  # the same absence, delivered again
    await _deliver(db_session, domain, v1, claim(v1, domain))  # and the original sighting

    assert (await signal_rows(db_session, domain))[0].lifecycle_status == "active"
    assert await events(db_session, domain) == before


async def test_history_applied_in_reverse_converges_to_the_same_current_state(db_session):
    """v1 (claim) -> v2 (no claim) -> v3 (claim), delivered forwards to one
    domain and backwards to another: same current revision, same lifecycle,
    same history rows. Only the audit trail differs - it records the
    transitions that were actually observed in each order."""
    forward, backward = fresh_domain(), fresh_domain()

    def history(domain):
        v1 = item(domain, revision="v1", at=ago(9), title="Acme raises $40M")
        v2 = item(domain, revision="v2", at=ago(5), title="Acme update")
        v3 = item(domain, revision="v3", at=ago(1), title="Acme raises $40M")
        return [(v1, (claim(v1, domain),)), (v2, ()), (v3, (claim(v3, domain),))]

    for source, claims in history(forward):
        await _deliver(db_session, forward, source, *claims)
    for source, claims in reversed(history(backward)):
        await _deliver(db_session, backward, source, *claims)

    def shape(heads, totals):
        return (
            heads.lifecycle_status,
            heads.invalidation_reason,
            heads.title,
            totals["revisions"],
            totals["evidence"],
            totals["signals"],
        )

    assert shape(await _heads(db_session, forward), await counts(db_session, forward)) == shape(
        await _heads(db_session, backward), await counts(db_session, backward)
    )
    forward_heads = await _heads(db_session, forward)
    assert forward_heads.lifecycle_status == "active"


# --- Stage 6 history hardening (migration 0e7063f774f7) -------------------------------


async def _refused(db_session, sql: str, **params) -> None:
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(text(sql), params)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE sourcing.company_signals SET domain = 'elsewhere.test' WHERE domain = :d",
        "UPDATE sourcing.company_signals SET signal_type = 'layoff' WHERE domain = :d",
        "UPDATE sourcing.company_signals SET claim_key = 'x' WHERE domain = :d",
        "UPDATE sourcing.company_signals SET first_observed_at = now() + interval '1 day' "
        "WHERE domain = :d",
        "UPDATE sourcing.company_signals SET last_observed_at = '2000-01-01' WHERE domain = :d",
        "UPDATE sourcing.signal_source_items SET normalized_url = 'https://elsewhere.test/x' "
        "WHERE normalized_url LIKE :l",
        "UPDATE sourcing.signal_source_items SET publisher_host = 'elsewhere.test' "
        "WHERE normalized_url LIKE :l",
        "UPDATE sourcing.signal_source_revisions SET last_observed_at = '2000-01-01' "
        "WHERE source_item_id IN (SELECT id FROM sourcing.signal_source_items "
        "WHERE normalized_url LIKE :l)",
        "UPDATE sourcing.signal_source_revisions SET first_attempt_id = NULL "
        "WHERE source_item_id IN (SELECT id FROM sourcing.signal_source_items "
        "WHERE normalized_url LIKE :l)",
        "UPDATE sourcing.signal_evidence SET attempt_id = NULL "
        "WHERE source_item_id IN (SELECT id FROM sourcing.signal_source_items "
        "WHERE normalized_url LIKE :l)",
    ],
)
async def test_what_a_row_is_about_and_when_it_was_seen_cannot_be_rewritten(
    db_session, domain, sql
):
    await _seed(db_session, domain)
    await _refused(db_session, sql, d=domain, l=f"https://{domain}/%")


async def test_observation_windows_may_still_widen_and_heads_still_move(db_session, domain):
    await _seed(db_session, domain)
    await db_session.execute(
        text(
            "UPDATE sourcing.company_signals SET first_observed_at = first_observed_at "
            "- interval '1 day', last_observed_at = last_observed_at + interval '1 hour', "
            "title = 'Acme raises $45M' WHERE domain = :d"
        ),
        {"d": domain},
    )


async def test_a_purge_time_cannot_be_rewritten(db_session, domain):
    await _seed(db_session, domain)
    where = (
        "WHERE source_item_id IN (SELECT id FROM sourcing.signal_source_items "
        "WHERE normalized_url LIKE :l)"
    )
    await db_session.execute(
        text(
            "UPDATE sourcing.signal_evidence SET excerpt = NULL, "
            f"excerpt_purged_at = clock_timestamp() {where}"
        ),
        {"l": f"https://{domain}/%"},
    )
    await _refused(
        db_session,
        f"UPDATE sourcing.signal_evidence SET excerpt_purged_at = '2000-01-01' {where}",
        l=f"https://{domain}/%",
    )


@pytest.mark.parametrize(
    "table", ["signal_evidence", "signal_status_events", "company_signals", "signal_source_items"]
)
async def test_history_cannot_be_truncated(db_session, table):
    await _refused(db_session, f"TRUNCATE sourcing.{table} CASCADE")


async def test_guard_functions_run_with_a_fixed_search_path(db_session):
    found = await rows(
        db_session,
        "SELECT p.proname, p.proconfig FROM pg_proc p JOIN pg_namespace n "
        "ON n.oid = p.pronamespace WHERE n.nspname = 'sourcing' AND p.proname LIKE 'signal_%guard'",
    )
    assert {row.proname for row in found} == {
        "signal_history_guard",
        "signal_head_guard",
        "signal_truncate_guard",
    }
    assert all(row.proconfig == ["search_path=pg_catalog, pg_temp"] for row in found)
