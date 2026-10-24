"""Builders and a harness for the people persistence tests (real Postgres).

Each test uses its own domain and commits for real, then cleans up by
domain. Cleanup deletes as the table owner - the only role the people
row guards let delete outside the definer functions (the local and CI
test role owns the schema). Backdating an observation for a retention test
needs the guards off, so it runs under session_replication_role = replica,
which needs a superuser (the local and CI test role is one).

All names are invented."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.db import people_lease as lease_db
from app.db import people_run as run_db
from app.db.people_ingest import PeopleApplyReport, apply_people_batch
from app.domain.people import (
    AffiliationKind,
    ChannelKind,
    ChannelOrigin,
    ChannelSubject,
    ObservedChannel,
    PageObservation,
    PeopleBatch,
    PeopleProvider,
)
from app.domain.people_attestation import (
    AttemptIdentity,
    ObservationAttestor,
    open_attempt_attestor,
)
from app.domain.people_identity import ChannelCandidate, PersonCandidate, resolve_people
from app.domain.people_keys import name_key
from app.domain.people_outcomes import (
    PeopleProviderOutcome,
    PeopleProviderReport,
    PeopleProviderStats,
)
from app.domain.people_suppression import Keyring
from tests.people_helpers import TEST_KEY_V1, TEST_KEY_V2, evidence, keyring, rev

FP = PeopleProvider.FIRST_PARTY
LEASE = timedelta(minutes=3)
CLAIM = timedelta(minutes=10)
RING: Keyring = keyring((1, "verify", TEST_KEY_V1), (2, "active", TEST_KEY_V2))
OK_REPORT = PeopleProviderReport(
    FP,
    PeopleProviderOutcome.SUCCEEDED,
    stats=PeopleProviderStats(requests_made=4, pages_found=1, pages_read=1),
)


def now() -> datetime:
    return datetime.now(UTC)


def fresh_domain() -> str:
    return f"p{uuid.uuid4().hex[:12]}.test"


@dataclass
class Card:
    name: str
    title: str | None = None
    kind: AffiliationKind = AffiliationKind.STAFF
    page: str = "team"
    emails: tuple[str, ...] = ()
    profiles: tuple[str, ...] = ()


@dataclass
class Page:
    path: str = "team"
    revision: str = "r1"
    complete: bool = True
    extra_listed: tuple[str, ...] = field(default_factory=tuple)


def page_url(domain: str, path: str) -> str:
    return f"https://{domain}/{path}"


def build_batch(
    domain: str,
    cards: Sequence[Card],
    *,
    pages: Sequence[Page] | None = None,
    observed: datetime | None = None,
    company_emails: Sequence[str] = (),
) -> PeopleBatch:
    """Resolve invented cards with the Stage 1 resolver into a batch, the
    way a provider will."""
    pages = list(pages) if pages is not None else [Page()]
    revisions = {p.path: f"{domain}/{p.path}/{p.revision}" for p in pages}
    candidates = []
    for card in cards:
        url = page_url(domain, card.page)
        ref = evidence(page=url, revision=revisions[card.page], excerpt=f"{card.name} {card.title}")
        channels = tuple(
            ChannelCandidate(
                ChannelKind.EMAIL, value, value.lower(), ChannelOrigin.PAGE_MAILTO, ref
            )
            for value in card.emails
        ) + tuple(
            ChannelCandidate(ChannelKind.PROFILE_LINK, value, value, ChannelOrigin.PAGE_LINK, ref)
            for value in card.profiles
        )
        candidates.append(PersonCandidate(card.name, card.kind, card.title, ref, channels))
    resolution = resolve_people(candidates, domain=domain)
    observations = []
    for p in pages:
        listed = {name_key(card.name) for card in cards if card.page == p.path}
        listed |= {name_key(name) for name in p.extra_listed}
        observations.append(
            PageObservation(
                normalized_url=page_url(domain, p.path),
                revision_hash=rev(revisions[p.path]),
                complete=p.complete,
                listed_name_keys=frozenset(listed),
                extractor_version="v1",
            )
        )
    company = tuple(
        ObservedChannel(
            subject=ChannelSubject.COMPANY,
            kind=ChannelKind.EMAIL,
            value=value,
            value_key=value.lower(),
            origin=ChannelOrigin.PAGE_MAILTO,
            evidence=(
                evidence(
                    page=page_url(domain, pages[0].path),
                    revision=revisions[pages[0].path],
                    excerpt=f"write to {value}",
                ),
            ),
        )
        for value in company_emails
    )
    return PeopleBatch(
        domain=domain,
        provider=FP,
        observed_at=observed or now(),
        pages=tuple(observations),
        people=resolution.people,
        company_channels=company,
    )


def attest_as_provider(attestor: ObservationAttestor, batch: PeopleBatch) -> PeopleBatch:
    """Test stand-in for the provider's D21 signing step, for batches built
    without a network: records a fetch of, and attests, every complete page
    (replacing any attestation it carried)."""
    pages = []
    for page in batch.pages:
        attestation = None
        if page.complete and page.extractor_version:
            attestation = attestor.attest(
                attestor.record_fetch(page.normalized_url),
                url=page.normalized_url,
                revision_hash=page.revision_hash,
                extractor_version=page.extractor_version,
            )
        pages.append(replace(page, attestation=attestation))
    return replace(batch, pages=tuple(pages))


_CLEANUP = (
    "DELETE FROM sourcing.people_evidence WHERE revision_id IN (SELECT rv.id FROM "
    "sourcing.people_page_revisions rv JOIN sourcing.people_pages pg ON pg.id = rv.page_id "
    "WHERE pg.domain = :d)",
    "DELETE FROM sourcing.person_listing_absences WHERE person_id IN "
    "(SELECT id FROM sourcing.persons WHERE domain = :d)",
    "DELETE FROM sourcing.person_roles WHERE affiliation_id IN (SELECT a.id FROM "
    "sourcing.person_affiliations a JOIN sourcing.persons p ON p.id = a.person_id "
    "WHERE p.domain = :d)",
    "DELETE FROM sourcing.contact_channels WHERE domain = :d",
    "DELETE FROM sourcing.person_affiliations WHERE person_id IN "
    "(SELECT id FROM sourcing.persons WHERE domain = :d)",
    "DELETE FROM sourcing.persons WHERE domain = :d",
    "DELETE FROM sourcing.people_page_observations WHERE revision_id IN (SELECT rv.id FROM "
    "sourcing.people_page_revisions rv JOIN sourcing.people_pages pg ON pg.id = rv.page_id "
    "WHERE pg.domain = :d)",
    "DELETE FROM sourcing.people_page_revisions WHERE page_id IN "
    "(SELECT id FROM sourcing.people_pages WHERE domain = :d)",
    "DELETE FROM sourcing.people_pages WHERE domain = :d",
    "DELETE FROM sourcing.people_provider_attempts WHERE domain = :d",
    "DELETE FROM sourcing.people_collection_states WHERE domain = :d",
    "DELETE FROM sourcing.people_runs WHERE domain = :d",
)


class PeopleHarness:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.domains: list[str] = []
        self.requests: list[uuid.UUID] = []
        self.attempts: dict[uuid.UUID, int] = {}

    def domain(self) -> str:
        domain = fresh_domain()
        self.domains.append(domain)
        return domain

    def session(self) -> AsyncSession:
        return AsyncSession(self.engine, expire_on_commit=False)

    async def lease(self, domain: str, *, duration: timedelta = LEASE) -> lease_db.PeopleLease:
        """A new run, claimed, and its lease - as orchestration holds them."""
        async with self.session() as db:
            run, _ = await run_db.create_or_get_existing(
                db, request_id=str(uuid.uuid4()), domain=domain
            )
            claim = await run_db.claim_run(db, run_id=run.id, ttl=CLAIM)
            assert claim is not None
            acquired = await lease_db.acquire_lease(
                db,
                domain=domain,
                provider=FP,
                run_id=run.id,
                duration=duration,
                run_attempt=claim.attempt,
            )
            await db.commit()
        assert acquired.lease is not None
        self.attempts[run.id] = claim.attempt
        return acquired.lease

    def attestor(self, lease: lease_db.PeopleLease) -> ObservationAttestor:
        """What orchestration opens for the attempt holding `lease`."""
        return open_attempt_attestor(
            AttemptIdentity(
                run_id=lease.run_id,
                claim_attempt=self.attempts[lease.run_id],
                lease_epoch=lease.epoch,
            )
        )

    async def apply(
        self,
        lease: lease_db.PeopleLease,
        batch: PeopleBatch,
        *,
        report: PeopleProviderReport = OK_REPORT,
        ring: Keyring = RING,
        release: bool = True,
        attestor: ObservationAttestor | None = None,
        attest: bool = True,
    ) -> PeopleApplyReport:
        """With `attestor`, applies the batch as-is with that attestor (a
        provider-attested batch). Otherwise `attest` stands in for the
        provider and orchestration (D21): a fresh attestor for this lease's
        attempt attests every complete page; attest=False applies the batch
        as-is with no attestor."""
        if attestor is None and attest:
            attestor = self.attestor(lease)
            batch = attest_as_provider(attestor, batch)
        async with self.session() as db:
            try:
                result = await apply_people_batch(
                    db,
                    lease=lease,
                    batch=batch,
                    report=report,
                    keyring=ring,
                    attestor=attestor,
                    release_lease=release,
                )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
        return result

    async def ingest(self, domain: str, cards: Sequence[Card], **kwargs: Any) -> PeopleApplyReport:
        return await self.apply(await self.lease(domain), build_batch(domain, cards, **kwargs))

    async def scalar(self, sql: str, **params: Any) -> Any:
        async with self.engine.connect() as connection:
            return await connection.scalar(text(sql), params)

    async def rows(self, sql: str, **params: Any) -> list[Any]:
        async with self.engine.connect() as connection:
            return list((await connection.execute(text(sql), params)).all())

    async def counts(self, domain: str) -> dict[str, int]:
        queries = {
            "persons": "SELECT count(*) FROM sourcing.persons WHERE domain = :d",
            "affiliations": "SELECT count(*) FROM sourcing.person_affiliations a "
            "JOIN sourcing.persons p ON p.id = a.person_id WHERE p.domain = :d",
            "roles": "SELECT count(*) FROM sourcing.person_roles r "
            "JOIN sourcing.person_affiliations a "
            "ON a.id = r.affiliation_id JOIN sourcing.persons p ON p.id = a.person_id "
            "WHERE p.domain = :d",
            "channels": "SELECT count(*) FROM sourcing.contact_channels WHERE domain = :d",
            "evidence": "SELECT count(*) FROM sourcing.people_evidence e JOIN "
            "sourcing.people_page_revisions rv ON rv.id = e.revision_id "
            "JOIN sourcing.people_pages pg "
            "ON pg.id = rv.page_id WHERE pg.domain = :d",
            "absences": "SELECT count(*) FROM sourcing.person_listing_absences ab JOIN "
            "sourcing.persons p ON p.id = ab.person_id WHERE p.domain = :d",
            "revisions": "SELECT count(*) FROM sourcing.people_page_revisions rv JOIN "
            "sourcing.people_pages pg ON pg.id = rv.page_id WHERE pg.domain = :d",
            "pages": "SELECT count(*) FROM sourcing.people_pages WHERE domain = :d",
            "attempts": "SELECT count(*) FROM sourcing.people_provider_attempts WHERE domain = :d",
        }
        return {name: int(await self.scalar(sql, d=domain)) for name, sql in queries.items()}

    async def backdate(self, sql: str, **params: Any) -> None:
        """Run an UPDATE with the people guards off (test setup only)."""
        async with self.engine.connect() as connection:
            await connection.execute(text("SET LOCAL session_replication_role = replica"))
            await connection.execute(text(sql), params)
            await connection.commit()

    async def cleanup(self) -> None:
        async with self.engine.connect() as connection:
            for domain in self.domains:
                for statement in _CLEANUP:
                    await connection.execute(text(statement), {"d": domain})
            if self.requests:
                ids = [str(request) for request in self.requests]
                await connection.execute(
                    text(
                        "DELETE FROM sourcing.people_suppressions "
                        "WHERE erasure_request_id = ANY(CAST(:ids AS uuid[]))"
                    ),
                    {"ids": ids},
                )
                await connection.execute(
                    text(
                        "DELETE FROM sourcing.people_erasure_requests "
                        "WHERE id = ANY(CAST(:ids AS uuid[]))"
                    ),
                    {"ids": ids},
                )
            await connection.commit()
