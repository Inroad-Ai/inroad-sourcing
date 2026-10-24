"""The PeopleBatch contract (DESIGN.md sections 3 and 5): what persistence
may rely on without re-reading anything."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime

import pytest

from app.domain.people import (
    MAX_EXCERPT_CHARS,
    AffiliationKind,
    ChannelKind,
    ChannelOrigin,
    ChannelSubject,
    EvidenceRef,
    ObservedAffiliation,
    ObservedChannel,
    ObservedPerson,
    PageObservation,
    PeopleBatch,
    PeopleInvariantError,
    PeopleProvider,
    Verification,
)
from app.domain.people_attestation import AttemptIdentity, open_attempt_attestor
from app.domain.people_keys import name_key
from tests.people_helpers import NOW, evidence, rev

KEY = name_key("Jane Doe")
EV = evidence()
PAGE = PageObservation(
    normalized_url="https://acme.com/team",
    revision_hash=rev("r1"),
    complete=True,
    listed_name_keys=frozenset({KEY}),
    extractor_version="v1",
)


def person(**overrides):
    values = {
        "domain": "acme.com",
        "name_key": KEY,
        "display_name": "Jane Doe",
        "affiliations": (ObservedAffiliation(AffiliationKind.STAFF, (), (EV,)),),
        "channels": (),
    }
    values.update(overrides)
    return ObservedPerson(**values)


def channel(**overrides):
    values = {
        "subject": ChannelSubject.PERSON,
        "kind": ChannelKind.EMAIL,
        "value": "jane@acme.com",
        "value_key": "jane@acme.com",
        "origin": ChannelOrigin.PAGE_MAILTO,
        "evidence": (EV,),
    }
    values.update(overrides)
    return ObservedChannel(**values)


def batch(**overrides):
    values = {
        "domain": "acme.com",
        "provider": PeopleProvider.FIRST_PARTY,
        "observed_at": NOW,
        "pages": (PAGE,),
        "people": (person(),),
    }
    values.update(overrides)
    return PeopleBatch(**values)


def test_valid_batch():
    assert batch().people[0].name_key == KEY


def test_only_the_first_party_provider_exists():
    assert {member.value for member in PeopleProvider} == {"first_party"}
    with pytest.raises(ValueError):
        PeopleProvider("vendor")
    with pytest.raises(PeopleInvariantError):
        batch(provider="vendor")


def test_channels_are_never_verified():
    assert {member.value for member in Verification} == {"unverified"}
    with pytest.raises(PeopleInvariantError):
        channel(verification="verified")


def test_observed_at_must_be_aware():
    with pytest.raises(PeopleInvariantError):
        batch(observed_at=datetime(2026, 10, 21))


def test_evidence_must_cite_a_page_revision_in_the_batch():
    stray = evidence(revision="other")
    with pytest.raises(PeopleInvariantError, match="cites a page revision"):
        batch(
            people=(
                person(affiliations=(ObservedAffiliation(AffiliationKind.STAFF, (), (stray,)),)),
            )
        )


def test_a_cited_page_must_list_the_person():
    with pytest.raises(PeopleInvariantError, match="lists that person"):
        batch(pages=(replace(PAGE, listed_name_keys=frozenset()),))


def test_person_belongs_to_batch_domain():
    with pytest.raises(PeopleInvariantError):
        batch(people=(person(domain="globex.com"),))


def test_profile_link_is_person_only_and_from_a_link():
    profile = channel(
        kind=ChannelKind.PROFILE_LINK,
        value="https://linkedin.com/in/jane-doe",
        value_key="https://linkedin.com/in/jane-doe",
        origin=ChannelOrigin.PAGE_LINK,
    )
    assert batch(people=(person(channels=(profile,)),))
    with pytest.raises(PeopleInvariantError):
        replace(profile, subject=ChannelSubject.COMPANY)
    with pytest.raises(PeopleInvariantError):
        replace(profile, origin=ChannelOrigin.PAGE_TEXT)


def test_a_channel_has_at_most_one_owner():
    other_key = name_key("Ola Nordmann")
    page = replace(PAGE, listed_name_keys=frozenset({KEY, other_key}))
    jane = person(channels=(channel(),))
    ola = person(name_key=other_key, display_name="Ola Nordmann", channels=(channel(),))
    with pytest.raises(PeopleInvariantError, match="one owner"):
        batch(pages=(page,), people=(jane, ola))
    inbox = channel(subject=ChannelSubject.COMPANY)
    with pytest.raises(PeopleInvariantError, match="one owner"):
        batch(people=(jane,), company_channels=(inbox,))


def test_person_carries_person_channels_only():
    with pytest.raises(PeopleInvariantError):
        person(channels=(channel(subject=ChannelSubject.COMPANY),))


def test_limits():
    with pytest.raises(PeopleInvariantError):
        replace(EV, excerpt="x" * (MAX_EXCERPT_CHARS + 1))
    with pytest.raises(PeopleInvariantError):
        EvidenceRef(EV.page_url, "not-a-hash", EV.method, "v1", "x")
    with pytest.raises(PeopleInvariantError):
        person(display_name="")
    with pytest.raises(PeopleInvariantError):
        channel(evidence=(EV, replace(EV, excerpt="b"), replace(EV, excerpt="c")))
    channels = tuple(channel(value=f"j{i}@acme.com", value_key=f"j{i}@acme.com") for i in range(4))
    with pytest.raises(PeopleInvariantError):
        person(channels=channels)


def test_invariant_messages_never_echo_values():
    with pytest.raises(PeopleInvariantError) as raised:
        person(domain="globex.com", display_name="x" * 500)
    assert "xxx" not in str(raised.value)


def test_one_affiliation_per_kind_and_person_needs_one():
    staff = ObservedAffiliation(AffiliationKind.STAFF, (), (EV,))
    with pytest.raises(PeopleInvariantError):
        person(affiliations=(staff, staff))
    with pytest.raises(PeopleInvariantError):
        person(affiliations=())


def test_a_complete_page_records_its_extractor_and_only_it_is_attested():
    with pytest.raises(PeopleInvariantError):
        replace(PAGE, extractor_version=None)
    assert not replace(PAGE, complete=False, extractor_version=None).complete
    attestor = open_attempt_attestor(AttemptIdentity(uuid.uuid4(), 1, 1))
    attested = attestor.attest(
        attestor.record_fetch(PAGE.normalized_url),
        url=PAGE.normalized_url,
        revision_hash=PAGE.revision_hash,
        extractor_version="v1",
    )
    with pytest.raises(PeopleInvariantError):
        replace(PAGE, complete=False, attestation=attested)
    shown = repr(replace(PAGE, attestation=attested))
    assert attested.fetch_id not in shown and attested.tag.hex() not in shown
    assert repr(attested) == "PageAttestation(<redacted>)"
