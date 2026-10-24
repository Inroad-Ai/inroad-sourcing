"""The only writer of people observations (PR #8 Stage 2). See
docs/people/DESIGN.md sections 7, 8 and 11. apply_people_batch never
commits: the caller commits on success and rolls back on any exception, so
a batch lands whole or not at all.

Order inside the transaction:
1. Transaction-local lock/statement timeouts.
2. Idempotency: an attempt row for (run, provider, epoch) already exists -
   ALREADY_APPLIED, nothing written.
3. The shared people write lock (erasure and retention hold it exclusive),
   then the fenced (domain, provider) state row lock - a stale or
   superseded worker is refused here, before any write.
4. The observation time, clamped to the database clock; a batch observed
   before the retention ceiling is refused whole (StaleObservationError) -
   a late replay must never bring back what retention removed.
5. Suppression, fail closed: the keyring must cover every key version in
   the ledger. A suppressed domain writes nothing; a suppressed person
   (by person, any-domain name, email or profile key) is dropped whole; a
   suppressed company inbox is dropped. Checked under the lock, so an
   erasure that committed first is always seen.
6. Identity against stored state (Stage 1 check_against_existing): a
   person whose new role conflicts with a still-current one, or whose
   channel is stored for someone else, is quarantined - not written, not
   merged. Only (name_key, reason) is reported.
7. Writes in a fixed order: pages and revisions by URL, persons by name
   key (affiliations, roles, channels, evidence), absences, qualifying page
   observations (D20; only for pages whose D21 attestation verifies with
   the attestor of this run's live claim attempt and this lease epoch),
   company channels, then the attempt row and the state row. Observation windows
   only widen; display values follow the newest observation (ties: the
   smaller value), so delivery order never decides the result.

Logs and exceptions carry codes, counts and ids only."""

from __future__ import annotations

import dataclasses
import hashlib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import people_suppression as ledger
from app.db.people_errors import StaleObservationError
from app.db.people_lease import PeopleLease, lock_fenced_state
from app.db.transaction_limits import bound_waits
from app.domain.job_board import DEFAULT_PERSISTENCE_POLICY, PersistencePolicy
from app.domain.people import (
    AffiliationKind,
    ChannelKind,
    ChannelSubject,
    EvidenceRef,
    ListingStatus,
    ObservedChannel,
    ObservedPerson,
    PageObservation,
    PeopleBatch,
    PeopleInvariantError,
    RoleFunction,
)
from app.domain.people_attestation import ObservationAttestor
from app.domain.people_currency import DEFAULT_CURRENCY_POLICY, CurrencyPolicy
from app.domain.people_identity import (
    ExistingRole,
    ExistingState,
    RejectedName,
    Resolution,
    ResolutionCounters,
    check_against_existing,
)
from app.domain.people_keys import name_key, name_key_form
from app.domain.people_listing import Absence, Sighting, listing_status
from app.domain.people_outcomes import PeopleProviderOutcome, PeopleProviderReport
from app.domain.people_retention import DEFAULT_RETENTION_POLICY, RetentionPolicy
from app.domain.people_suppression import (
    Keyring,
    SubjectIdentifiers,
    SuppressionKey,
    SuppressionKind,
    domain_key,
    lookup_keys,
    matched_kinds,
)
from app.models.contact_channel import ContactChannel
from app.models.people_collection_state import PeopleCollectionState as State
from app.models.people_evidence import PeopleEvidence
from app.models.people_page import PeoplePage
from app.models.people_page_observation import PeoplePageObservation
from app.models.people_page_revision import PeoplePageRevision
from app.models.people_provider_attempt import PeopleProviderAttempt
from app.models.people_run import PeopleRun
from app.models.person import Person
from app.models.person_affiliation import PersonAffiliation
from app.models.person_listing_absence import PersonListingAbsence
from app.models.person_role import PersonRole

# The value an existing company inbox shows as "owner" when a person channel
# collides with it. Never a valid name key, so it always conflicts.
_COMPANY_OWNER = "company"

_DATA_OUTCOMES = frozenset(
    {
        PeopleProviderOutcome.SUCCEEDED,
        PeopleProviderOutcome.NO_SOURCES,
        PeopleProviderOutcome.PARTIAL,
    }
)
_COMPLETE_OUTCOMES = frozenset({PeopleProviderOutcome.SUCCEEDED, PeopleProviderOutcome.NO_SOURCES})


class PeopleApplyStatus(StrEnum):
    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"


@dataclass(frozen=True)
class PeopleApplyReport:
    status: PeopleApplyStatus
    domain_suppressed: bool = False
    people_written: int = 0
    people_suppressed: int = 0
    quarantined: tuple[RejectedName, ...] = ()
    company_channels_written: int = 0
    company_channels_dropped: int = 0
    absences_recorded: int = 0
    # Complete revisions whose absences were withheld: more than half of the
    # page's previously listed people would vanish at once - a layout
    # change is likelier than a departure (Stage 4, DESIGN.md section 21).
    absences_withheld: int = 0
    # D20: qualifying page observations recorded by this batch.
    page_observations_recorded: int = 0
    # D21: complete pages that recorded no observation because their
    # attestation was missing or did not verify for this attempt.
    page_observations_unattested: int = 0


def _check_inputs(lease: PeopleLease, batch: PeopleBatch, report: PeopleProviderReport) -> None:
    if batch.domain != lease.domain or batch.provider is not lease.provider:
        raise ValueError("batch and lease are for different (domain, provider)")
    if report.provider is not lease.provider:
        raise ValueError("report and lease are for different providers")
    if report.outcome in (PeopleProviderOutcome.DISABLED, PeopleProviderOutcome.SKIPPED):
        raise ValueError("a provider that did not run has no batch to apply")
    if report.outcome is PeopleProviderOutcome.FAILED and (
        batch.pages or batch.people or batch.company_channels
    ):
        raise ValueError("a failed collection carries no observations")
    for person in batch.people:
        # The person key must be the key of its own display name: the
        # any-domain suppression key is derived from the name, and a batch
        # that disagreed could slip past it.
        if person.name_key != name_key(person.display_name):
            raise PeopleInvariantError("person name key does not match its display name")


async def apply_people_batch(
    db: AsyncSession,
    *,
    lease: PeopleLease,
    batch: PeopleBatch,
    report: PeopleProviderReport,
    keyring: Keyring,
    attestor: ObservationAttestor | None,
    release_lease: bool = False,
    persistence: PersistencePolicy = DEFAULT_PERSISTENCE_POLICY,
    retention: RetentionPolicy = DEFAULT_RETENTION_POLICY,
    currency: CurrencyPolicy = DEFAULT_CURRENCY_POLICY,
) -> PeopleApplyReport:
    """`attestor` is the attempt's (D21), passed by orchestration; None
    writes everything else but records no qualifying page observation."""
    _check_inputs(lease, batch, report)
    await bound_waits(db, persistence)
    if await _already_applied(db, lease):
        return PeopleApplyReport(PeopleApplyStatus.ALREADY_APPLIED)

    await ledger.take_shared_write_lock(db)
    db_now = await lock_fenced_state(db, lease)
    observed = min(batch.observed_at, db_now)
    if observed < db_now - retention.observation_retention:
        raise StaleObservationError()

    result = PeopleApplyReport(PeopleApplyStatus.APPLIED)
    if report.outcome in _DATA_OUTCOMES:
        result = await _apply_observations(
            db,
            lease=lease,
            batch=batch,
            keyring=keyring,
            attestor=attestor,
            observed=observed,
            db_now=db_now,
            currency=currency,
        )
    await _record_attempt(db, lease=lease, report=report, observed=observed, result=result)
    await _update_state(db, lease=lease, report=report, observed=observed, release=release_lease)
    return result


async def _already_applied(db: AsyncSession, lease: PeopleLease) -> bool:
    found = await db.scalar(
        select(func.count())
        .select_from(PeopleProviderAttempt)
        .where(
            PeopleProviderAttempt.people_run_id == lease.run_id,
            PeopleProviderAttempt.provider == lease.provider.value,
            PeopleProviderAttempt.lease_epoch == lease.epoch,
        )
    )
    return bool(found)


# --- observations ---------------------------------------------------------------


async def _apply_observations(
    db: AsyncSession,
    *,
    lease: PeopleLease,
    batch: PeopleBatch,
    keyring: Keyring,
    attestor: ObservationAttestor | None,
    observed: datetime,
    db_now: datetime,
    currency: CurrencyPolicy,
) -> PeopleApplyReport:
    domain = batch.domain
    keyring.require_versions(await ledger.versions_in_use(db))
    if await ledger.domain_suppressed(db, domain):
        return PeopleApplyReport(
            PeopleApplyStatus.APPLIED,
            domain_suppressed=True,
            people_suppressed=len(batch.people),
            company_channels_dropped=len(batch.company_channels),
        )

    people, company, suppressed, company_suppressed = await _drop_suppressed(
        db, batch, keyring=keyring
    )
    people, quarantined = await _quarantine_conflicts(
        db, domain, people, now=db_now, window=currency.role_window
    )
    company, company_owned = await _drop_company_owned_elsewhere(db, domain, company, people)

    revisions = await _write_pages(db, batch, people, company, observed=observed)
    for person in sorted(people, key=lambda item: item.name_key):
        await _write_person(db, person, revisions, observed=observed)
    versions = {
        page.normalized_url: {page.extractor_version}
        for page in batch.pages
        if page.complete and page.extractor_version
    }
    absences, withheld = await _record_absences(db, domain, batch.pages, revisions, versions)
    scans, unattested = await _record_page_observations(
        db, lease=lease, batch=batch, revisions=revisions, observed=observed, attestor=attestor
    )
    for channel in sorted(company, key=lambda item: (item.kind.value, item.value_key)):
        channel_id = await _write_channel(db, domain, None, channel, observed=observed)
        await _write_evidence(db, revisions, channel.evidence, channel_id=channel_id)

    return PeopleApplyReport(
        PeopleApplyStatus.APPLIED,
        people_written=len(people),
        people_suppressed=suppressed,
        quarantined=quarantined,
        company_channels_written=len(company),
        company_channels_dropped=company_suppressed + company_owned,
        absences_recorded=absences,
        absences_withheld=withheld,
        page_observations_recorded=scans,
        page_observations_unattested=unattested,
    )


def _subject(person: ObservedPerson) -> SubjectIdentifiers:
    return SubjectIdentifiers(
        domain=person.domain,
        name_key=person.name_key,
        name_key_form=name_key_form(person.display_name),
        email_value_keys=tuple(c.value_key for c in person.channels if c.kind is ChannelKind.EMAIL),
        profile_value_keys=tuple(
            c.value_key for c in person.channels if c.kind is ChannelKind.PROFILE_LINK
        ),
    )


async def _drop_suppressed(
    db: AsyncSession, batch: PeopleBatch, *, keyring: Keyring
) -> tuple[list[ObservedPerson], list[ObservedChannel], int, int]:
    subjects = [(person, _subject(person)) for person in batch.people]
    keys: list[SuppressionKey] = [domain_key(batch.domain)]
    for _, subject in subjects:
        for kind, fields in subject.hmac_subjects():
            keys.extend(lookup_keys(kind, fields, keyring))
    company_keys = {
        channel.value_key: lookup_keys(SuppressionKind.EMAIL, (channel.value_key,), keyring)
        for channel in batch.company_channels
        if channel.kind is ChannelKind.EMAIL
    }
    for found in company_keys.values():
        keys.extend(found)
    present = await ledger.load_matches(db, keys)

    people = [
        person for person, subject in subjects if not matched_kinds(subject, present, keyring)
    ]
    company = [
        channel
        for channel in batch.company_channels
        if not any(present.contains(key) for key in company_keys.get(channel.value_key, ()))
    ]
    return (
        people,
        company,
        len(batch.people) - len(people),
        len(batch.company_channels) - len(company),
    )


async def _quarantine_conflicts(
    db: AsyncSession,
    domain: str,
    people: Sequence[ObservedPerson],
    *,
    now: datetime,
    window: timedelta,
) -> tuple[list[ObservedPerson], tuple[RejectedName, ...]]:
    if not people:
        return [], ()
    keys = [person.name_key for person in people]
    roles: dict[str, list[ExistingRole]] = defaultdict(list)
    rows = await db.execute(
        select(
            Person.name_key,
            PersonAffiliation.kind,
            PersonRole.function,
            PersonRole.last_observed_at,
        )
        .join(PersonAffiliation, PersonAffiliation.person_id == Person.id)
        .join(PersonRole, PersonRole.affiliation_id == PersonAffiliation.id)
        .where(Person.domain == domain, Person.name_key.in_(keys))
    )
    for row in rows:
        roles[row.name_key].append(
            ExistingRole(
                AffiliationKind(row.kind), RoleFunction(row.function), row.last_observed_at
            )
        )

    slots = {(c.kind.value, c.value_key) for person in people for c in person.channels}
    owners: dict[tuple[ChannelKind, str], str] = {}
    if slots:
        found = await db.execute(
            select(ContactChannel.kind, ContactChannel.value_key, Person.name_key)
            .outerjoin(Person, Person.id == ContactChannel.person_id)
            .where(
                ContactChannel.domain == domain,
                tuple_(ContactChannel.kind, ContactChannel.value_key).in_(sorted(slots)),
            )
        )
        for owner in found:
            owners[(ChannelKind(owner.kind), owner.value_key)] = owner.name_key or _COMPANY_OWNER

    listings = await _listing_statuses(db, domain, keys)
    state = ExistingState(
        roles=roles,
        channel_owners=owners,
        no_longer_listed=frozenset(
            key for key, status in listings.items() if status is ListingStatus.NO_LONGER_LISTED
        ),
    )
    checked = check_against_existing(
        Resolution(people=tuple(people), rejected=(), counters=ResolutionCounters()),
        state,
        now=now,
        current_window=window,
    )
    return list(checked.people), checked.rejected


async def _listing_statuses(
    db: AsyncSession, domain: str, keys: Sequence[str]
) -> dict[str, ListingStatus]:
    """Listing status from evidence (D20, DESIGN.md section 23).

    Sightings: every revision that lists the person (their affiliation
    evidence), at its last observation - any observation of a payload that
    lists someone shows them present, and a later sighting only delays an
    absence: conservative.

    Absences: one per *qualifying page observation* (people_page_observations)
    of a revision that does not list the person (their absence row on it),
    and only when read by an extractor version that also read one of the
    person's sightings on that page. Never the revision's observation
    window. Stage 1's listing_status then requires two such absences, at
    least 24 h apart, after the last sighting on the same page."""
    sightings: dict[str, list[Sighting]] = defaultdict(list)
    versions: dict[tuple[str, str], set[str]] = defaultdict(set)
    rows = await db.execute(
        select(
            Person.name_key,
            PeoplePage.normalized_url,
            PeoplePageRevision.last_observed_at,
            PeopleEvidence.extractor_version,
        )
        .join(PersonAffiliation, PersonAffiliation.person_id == Person.id)
        .join(PeopleEvidence, PeopleEvidence.affiliation_id == PersonAffiliation.id)
        .join(PeoplePageRevision, PeoplePageRevision.id == PeopleEvidence.revision_id)
        .join(PeoplePage, PeoplePage.id == PeoplePageRevision.page_id)
        .where(Person.domain == domain, Person.name_key.in_(keys))
    )
    for row in rows:
        sightings[row.name_key].append(Sighting(row.normalized_url, row.last_observed_at))
        versions[(row.name_key, row.normalized_url)].add(row.extractor_version)
    absences: dict[str, list[Absence]] = defaultdict(list)
    rows = await db.execute(
        select(
            Person.name_key,
            PeoplePage.normalized_url,
            PeoplePageObservation.observed_at,
            PeoplePageObservation.extractor_version,
        )
        .join(PersonListingAbsence, PersonListingAbsence.person_id == Person.id)
        .join(
            PeoplePageObservation,
            PeoplePageObservation.revision_id == PersonListingAbsence.revision_id,
        )
        .join(PeoplePageRevision, PeoplePageRevision.id == PersonListingAbsence.revision_id)
        .join(PeoplePage, PeoplePage.id == PeoplePageRevision.page_id)
        .where(Person.domain == domain, Person.name_key.in_(keys))
    )
    for row in rows:
        if row.extractor_version in versions[(row.name_key, row.normalized_url)]:
            # Each row is one independent qualifying scan of a complete page.
            absences[row.name_key].append(Absence(row.normalized_url, row.observed_at, True))
    return {key: listing_status(sightings[key], absences[key]) for key in keys}


async def _drop_company_owned_elsewhere(
    db: AsyncSession,
    domain: str,
    company: Sequence[ObservedChannel],
    people: Sequence[ObservedPerson],
) -> tuple[list[ObservedChannel], int]:
    """A company inbox whose value already belongs to a person (stored, or
    in this batch) is dropped: a value has one owner."""
    if not company:
        return [], 0
    batch_slots = {(c.kind, c.value_key) for person in people for c in person.channels}
    stored = await db.execute(
        select(ContactChannel.kind, ContactChannel.value_key).where(
            ContactChannel.domain == domain,
            ContactChannel.subject == ChannelSubject.PERSON.value,
            tuple_(ContactChannel.kind, ContactChannel.value_key).in_(
                sorted({(c.kind.value, c.value_key) for c in company})
            ),
        )
    )
    stored_slots = {(ChannelKind(row.kind), row.value_key) for row in stored}
    kept = [
        channel
        for channel in company
        if (channel.kind, channel.value_key) not in batch_slots | stored_slots
    ]
    return kept, len(company) - len(kept)


# --- writes ----------------------------------------------------------------------


def _cited(
    people: Sequence[ObservedPerson], company: Sequence[ObservedChannel]
) -> set[tuple[str, str]]:
    refs: list[EvidenceRef] = []
    for person in people:
        refs.extend(person.evidence())
    for channel in company:
        refs.extend(channel.evidence)
    return {(ref.page_url, ref.revision_hash) for ref in refs}


async def _write_pages(
    db: AsyncSession,
    batch: PeopleBatch,
    people: Sequence[ObservedPerson],
    company: Sequence[ObservedChannel],
    *,
    observed: datetime,
) -> dict[tuple[str, str], tuple[UUID, UUID, bool]]:
    """Write the page revisions that matter: those cited by a written
    observation, and complete revisions of pages already on record (they
    can record absences). A page that only listed suppressed or quarantined
    people is not stored - its URL may itself name them."""
    cited = _cited(people, company)
    existing_pages = set(
        await db.scalars(
            select(PeoplePage.normalized_url).where(
                PeoplePage.domain == batch.domain,
                PeoplePage.normalized_url.in_([page.normalized_url for page in batch.pages]),
            )
        )
    )
    written: dict[tuple[str, str], tuple[UUID, UUID, bool]] = {}
    for page in sorted(batch.pages, key=lambda item: item.normalized_url):
        slot = (page.normalized_url, page.revision_hash)
        if slot not in cited and not (page.complete and page.normalized_url in existing_pages):
            continue
        page_id = await _upsert_page(db, batch.domain, page.normalized_url, observed)
        revision_id = await _upsert_revision(db, page_id, page, observed)
        written[slot] = (page_id, revision_id, page.complete)
    return written


async def _upsert_page(db: AsyncSession, domain: str, url: str, observed: datetime) -> UUID:
    stmt = insert(PeoplePage).values(
        domain=domain, normalized_url=url, first_observed_at=observed, last_observed_at=observed
    )
    page_id = await db.scalar(
        stmt.on_conflict_do_update(
            index_elements=["domain", "normalized_url"],
            set_=_window(PeoplePage, stmt),
        ).returning(PeoplePage.id)
    )
    assert page_id is not None
    return page_id


async def _upsert_revision(
    db: AsyncSession, page_id: UUID, page: PageObservation, observed: datetime
) -> UUID:
    stmt = insert(PeoplePageRevision).values(
        page_id=page_id,
        revision_hash=page.revision_hash,
        complete=page.complete,
        first_observed_at=observed,
        last_observed_at=observed,
    )
    revision_id = await db.scalar(
        stmt.on_conflict_do_update(
            index_elements=["page_id", "revision_hash"],
            set_={
                **_window(PeoplePageRevision, stmt),
                # Same payload, same truth: complete may only become true.
                "complete": PeoplePageRevision.complete | stmt.excluded.complete,
            },
        ).returning(PeoplePageRevision.id)
    )
    assert revision_id is not None
    return revision_id


def _window(model: Any, stmt: Any) -> dict[str, Any]:
    return {
        "first_observed_at": func.least(model.first_observed_at, stmt.excluded.first_observed_at),
        "last_observed_at": func.greatest(model.last_observed_at, stmt.excluded.last_observed_at),
    }


def _newest(model: Any, stmt: Any, column: str) -> Any:
    """The newer observation's value; on an exact time tie, the smaller
    value - so the result never depends on commit order."""
    current = getattr(model, column)
    incoming = getattr(stmt.excluded, column)
    return case(
        (stmt.excluded.last_observed_at > model.last_observed_at, incoming),
        (
            and_(
                stmt.excluded.last_observed_at == model.last_observed_at,
                incoming < current,
            ),
            incoming,
        ),
        else_=current,
    )


async def _write_person(
    db: AsyncSession,
    person: ObservedPerson,
    revisions: dict[tuple[str, str], tuple[UUID, UUID, bool]],
    *,
    observed: datetime,
) -> None:
    stmt = insert(Person).values(
        domain=person.domain,
        name_key=person.name_key,
        display_name=person.display_name,
        first_observed_at=observed,
        last_observed_at=observed,
    )
    person_id = await db.scalar(
        stmt.on_conflict_do_update(
            index_elements=["domain", "name_key"],
            set_={
                **_window(Person, stmt),
                "display_name": _newest(Person, stmt, "display_name"),
                "updated_at": func.clock_timestamp(),
            },
        ).returning(Person.id)
    )
    assert person_id is not None
    for affiliation in sorted(person.affiliations, key=lambda item: item.kind.value):
        aff = insert(PersonAffiliation).values(
            person_id=person_id,
            kind=affiliation.kind.value,
            first_observed_at=observed,
            last_observed_at=observed,
        )
        affiliation_id = await db.scalar(
            aff.on_conflict_do_update(
                index_elements=["person_id", "kind"], set_=_window(PersonAffiliation, aff)
            ).returning(PersonAffiliation.id)
        )
        assert affiliation_id is not None
        await _write_evidence(db, revisions, affiliation.evidence, affiliation_id=affiliation_id)
        for role in sorted(affiliation.roles, key=lambda item: item.title_key):
            rol = insert(PersonRole).values(
                affiliation_id=affiliation_id,
                title_key=role.title_key,
                title=role.title,
                function=role.function.value,
                seniority=role.seniority.value,
                lexicon_version=role.lexicon_version,
                first_observed_at=observed,
                last_observed_at=observed,
            )
            role_id = await db.scalar(
                rol.on_conflict_do_update(
                    index_elements=["affiliation_id", "title_key"],
                    set_={
                        **_window(PersonRole, rol),
                        **{
                            column: _newest(PersonRole, rol, column)
                            for column in ("title", "function", "seniority", "lexicon_version")
                        },
                    },
                ).returning(PersonRole.id)
            )
            assert role_id is not None
            await _write_evidence(db, revisions, role.evidence, role_id=role_id)
    for channel in sorted(person.channels, key=lambda item: (item.kind.value, item.value_key)):
        channel_id = await _write_channel(db, person.domain, person_id, channel, observed=observed)
        await _write_evidence(db, revisions, channel.evidence, channel_id=channel_id)


async def _write_channel(
    db: AsyncSession,
    domain: str,
    person_id: UUID | None,
    channel: ObservedChannel,
    *,
    observed: datetime,
) -> UUID:
    stmt = insert(ContactChannel).values(
        domain=domain,
        subject=channel.subject.value,
        person_id=person_id,
        kind=channel.kind.value,
        value=channel.value,
        value_key=channel.value_key,
        origin=channel.origin.value,
        verification=channel.verification.value,
        first_observed_at=observed,
        last_observed_at=observed,
    )
    channel_id = await db.scalar(
        stmt.on_conflict_do_update(
            index_elements=["domain", "kind", "value_key"],
            set_={
                **_window(ContactChannel, stmt),
                "value": _newest(ContactChannel, stmt, "value"),
                "origin": _newest(ContactChannel, stmt, "origin"),
            },
            # Defense in depth: never touch a row that belongs to another
            # owner (the conflict checks above already exclude it).
            where=and_(
                ContactChannel.subject == stmt.excluded.subject,
                ContactChannel.person_id.is_not_distinct_from(stmt.excluded.person_id),
            ),
        ).returning(ContactChannel.id)
    )
    if channel_id is None:
        raise PeopleInvariantError("a channel value belongs to another owner")
    return channel_id


async def _write_evidence(
    db: AsyncSession,
    revisions: dict[tuple[str, str], tuple[UUID, UUID, bool]],
    refs: Sequence[EvidenceRef],
    *,
    affiliation_id: UUID | None = None,
    role_id: UUID | None = None,
    channel_id: UUID | None = None,
) -> None:
    for ref in sorted(refs, key=lambda item: (item.page_url, item.revision_hash, item.excerpt)):
        found = revisions.get((ref.page_url, ref.revision_hash))
        if found is None:
            raise PeopleInvariantError("evidence cites a revision that was not written")
        await db.execute(
            insert(PeopleEvidence)
            .values(
                revision_id=found[1],
                affiliation_id=affiliation_id,
                role_id=role_id,
                channel_id=channel_id,
                method=ref.method.value,
                extractor_version=ref.extractor_version,
                excerpt=ref.excerpt,
                excerpt_sha256=hashlib.sha256(ref.excerpt.encode()).hexdigest(),
            )
            .on_conflict_do_nothing()
        )


async def _record_page_observations(
    db: AsyncSession,
    *,
    lease: PeopleLease,
    batch: PeopleBatch,
    revisions: dict[tuple[str, str], tuple[UUID, UUID, bool]],
    observed: datetime,
    attestor: ObservationAttestor | None,
) -> tuple[int, int]:
    """D20: one row per qualifying scan. D21: a page qualifies only if it is
    complete (confidently and fully parsed: not truncated, unsupported,
    zero-person or ambiguous), its revision was written, and its
    attestation verifies with the attestor of this exact attempt:
    - the attestor's run and lease epoch are this lease's, and its claim
      attempt is the run's live claim (read here, FOR SHARE, so a takeover
      cannot commit underneath);
    - the tag covers this page's URL, revision and extractor version, and
      this attempt's run, claim attempt, epoch and fetch identity;
    - each fetch identity verifies once.
    So neither a forged batch, nor a replay, nor cached output re-applied
    under a later lease counts as a fresh scan, and an attestation never
    authorizes another page or revision. Called inside the fenced
    transaction, after the suppression and lease checks; the unique
    (revision, run, epoch) key still makes a replay add nothing.

    Returns (recorded, unattested)."""
    candidates = [
        (page, found)
        for page in sorted(batch.pages, key=lambda item: item.normalized_url)
        if page.complete
        and page.extractor_version
        and (found := revisions.get((page.normalized_url, page.revision_hash))) is not None
    ]
    if not candidates:
        return 0, 0
    if not await _attests_this_attempt(db, lease, attestor):
        return 0, len(candidates)
    assert attestor is not None
    recorded = unattested = 0
    for page, found in candidates:
        assert page.extractor_version is not None
        if not attestor.verify(
            page.attestation,
            url=page.normalized_url,
            revision_hash=page.revision_hash,
            extractor_version=page.extractor_version,
        ):
            unattested += 1
            continue
        inserted = await db.scalar(
            insert(PeoplePageObservation)
            .values(
                revision_id=found[1],
                people_run_id=lease.run_id,
                lease_epoch=lease.epoch,
                observed_at=observed,
                extractor_version=page.extractor_version,
            )
            .on_conflict_do_nothing()
            .returning(PeoplePageObservation.id)
        )
        recorded += inserted is not None
    return recorded, unattested


async def _attests_this_attempt(
    db: AsyncSession, lease: PeopleLease, attestor: ObservationAttestor | None
) -> bool:
    if attestor is None or not attestor.is_open:
        return False
    identity = attestor.identity
    if identity.run_id != lease.run_id or identity.lease_epoch != lease.epoch:
        return False
    live_attempt = await db.scalar(
        select(PeopleRun.attempt)
        .where(
            PeopleRun.id == lease.run_id,
            PeopleRun.status == "running",
            PeopleRun.claim_expires_at > func.clock_timestamp(),
        )
        .with_for_update(read=True)
    )
    return live_attempt == identity.claim_attempt


async def _record_absences(
    db: AsyncSession,
    domain: str,
    pages: Sequence[PageObservation],
    revisions: dict[tuple[str, str], tuple[UUID, UUID, bool]],
    versions: dict[str, set[str]],
) -> tuple[int, int]:
    """For each complete revision written: everyone this page listed before
    who is not listed now. Only from comparable observations:
    - the revision is complete (a confident parse of the whole page; never
      truncated, unsupported, zero-person or ambiguous);
    - the earlier sighting was read by the same extractor version;
    - it is not a collapse: when more than half of the page's previously
      listed people (and more than one) would be absent at once, nothing is
      recorded for that revision.
    Returns (recorded, withheld revisions)."""
    recorded = 0
    withheld = 0
    for page in sorted(pages, key=lambda item: item.normalized_url):
        found = revisions.get((page.normalized_url, page.revision_hash))
        page_versions = versions.get(page.normalized_url, set())
        if found is None or not page.complete or not page_versions:
            continue
        page_id, revision_id, _ = found
        rows = await db.execute(
            select(Person.id, Person.name_key)
            .distinct()
            .join(PersonAffiliation, PersonAffiliation.person_id == Person.id)
            .join(PeopleEvidence, PeopleEvidence.affiliation_id == PersonAffiliation.id)
            .join(PeoplePageRevision, PeoplePageRevision.id == PeopleEvidence.revision_id)
            .where(
                Person.domain == domain,
                PeoplePageRevision.page_id == page_id,
                PeoplePageRevision.id != revision_id,
                PeopleEvidence.extractor_version.in_(sorted(page_versions)),
            )
            .order_by(Person.name_key)
        )
        prior = list(rows)
        absent = [row for row in prior if row.name_key not in page.listed_name_keys]
        if len(absent) > 1 and len(absent) * 2 > len(prior):
            withheld += 1
            continue
        for row in absent:
            inserted = await db.scalar(
                insert(PersonListingAbsence)
                .values(person_id=row.id, revision_id=revision_id)
                .on_conflict_do_nothing()
                .returning(PersonListingAbsence.id)
            )
            recorded += inserted is not None
    return recorded, withheld


# --- attempt and state -------------------------------------------------------------


async def _record_attempt(
    db: AsyncSession,
    *,
    lease: PeopleLease,
    report: PeopleProviderReport,
    observed: datetime,
    result: PeopleApplyReport,
) -> None:
    stats = dataclasses.asdict(report.stats)
    stats["limits_hit"] = [code.value for code in report.stats.limits_hit]
    stats["suppressed"] = stats.get("suppressed", 0) + result.people_suppressed
    stats["identity_conflict_existing"] = stats.get("identity_conflict_existing", 0) + len(
        result.quarantined
    )
    await db.execute(
        insert(PeopleProviderAttempt)
        .values(
            people_run_id=lease.run_id,
            domain=lease.domain,
            provider=lease.provider.value,
            lease_epoch=lease.epoch,
            observed_at=observed,
            outcome=report.outcome.value,
            failure_code=report.failure_code.value if report.failure_code else None,
            stats=stats,
        )
        .on_conflict_do_nothing()
    )


async def _update_state(
    db: AsyncSession,
    *,
    lease: PeopleLease,
    report: PeopleProviderReport,
    observed: datetime,
    release: bool,
) -> None:
    usable = report.outcome in _DATA_OUTCOMES
    complete = report.outcome in _COMPLETE_OUTCOMES
    values: dict[str, Any] = {
        "last_attempt_at": observed,
        "last_attempt_run_id": lease.run_id,
        "last_attempt_outcome": report.outcome.value,
        "last_failure_code": report.failure_code.value if report.failure_code else None,
        "consecutive_failures": 0 if usable else State.consecutive_failures + 1,
        "updated_at": func.clock_timestamp(),
    }
    if usable:
        values["last_usable_at"] = func.greatest(State.last_usable_at, observed)
    if complete:
        values["last_complete_at"] = func.greatest(State.last_complete_at, observed)
    if release:
        values["lease_expires_at"] = func.clock_timestamp()
    await db.execute(
        update(State)
        .where(State.domain == lease.domain, State.provider == lease.provider.value)
        .values(**values)
    )
