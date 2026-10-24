"""D21 attestor (app/domain/people_attestation.py): what an attestation
binds, what refuses it, its lifetime, and the only call sites allowed to
open, sign and verify (DESIGN.md section 25). Pure; no database."""

from __future__ import annotations

import ast
import copy
import pickle
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from app.domain.people_attestation import (
    AttemptIdentity,
    AttestationError,
    ObservationAttestor,
    open_attempt_attestor,
)
from tests.people_helpers import rev

ROOT = Path(__file__).resolve().parents[1]


def _identity(**overrides) -> AttemptIdentity:
    values = {"run_id": uuid.UUID(int=1), "claim_attempt": 1, "lease_epoch": 1}
    return AttemptIdentity(**{**values, **overrides})


URL, REV, VERSION = "https://acme.test/team", rev("r1"), "v1"


def _signed(attestor: ObservationAttestor, url: str = URL):
    return attestor.attest(
        attestor.record_fetch(url), url=url, revision_hash=REV, extractor_version=VERSION
    )


# --- the attestor ----------------------------------------------------------------------


def test_an_attestation_verifies_once_for_exactly_its_page():
    attestor = open_attempt_attestor(_identity())
    signed = _signed(attestor)
    exact = {"url": URL, "revision_hash": REV, "extractor_version": VERSION}
    for changed in (
        {"url": "https://acme.test/about"},
        {"revision_hash": rev("r2")},
        {"extractor_version": "v2"},
    ):
        assert not attestor.verify(signed, **{**exact, **changed})
    assert attestor.verify(signed, **exact)
    assert not attestor.verify(signed, **exact)  # a replayed receipt


def test_a_tampered_tag_or_fetch_id_is_refused():
    attestor = open_attempt_attestor(_identity())
    signed = _signed(attestor)
    exact = {"url": URL, "revision_hash": REV, "extractor_version": VERSION}
    flipped = bytes([signed.tag[0] ^ 1]) + signed.tag[1:]
    assert not attestor.verify(replace(signed, tag=flipped), **exact)
    other = attestor.record_fetch(URL)  # a real fetch id of the same page, never attested
    assert not attestor.verify(replace(signed, fetch_id=other.fetch_id), **exact)
    assert attestor.verify(signed, **exact)


@pytest.mark.parametrize(
    "other",
    [
        _identity(),  # same identity, a different attempt's key
        _identity(run_id=uuid.UUID(int=2)),
        _identity(claim_attempt=2),
        _identity(lease_epoch=2),
    ],
)
def test_no_other_attestor_verifies_an_attestation(other):
    signed = _signed(open_attempt_attestor(_identity()))
    assert not open_attempt_attestor(other).verify(
        signed, url=URL, revision_hash=REV, extractor_version=VERSION
    )


def test_one_pages_attestation_never_authorizes_another():
    attestor = open_attempt_attestor(_identity())
    team = _signed(attestor)
    about = "https://acme.test/about"
    attestor.record_fetch(about)
    assert not attestor.verify(team, url=about, revision_hash=REV, extractor_version=VERSION)


def test_only_a_recorded_fetch_of_the_same_page_is_attested_and_only_once():
    attestor = open_attempt_attestor(_identity())
    fetch = attestor.record_fetch(URL)
    with pytest.raises(AttestationError):
        attestor.attest(
            fetch, url="https://acme.test/about", revision_hash=REV, extractor_version=VERSION
        )
    foreign = open_attempt_attestor(_identity()).record_fetch(URL)
    with pytest.raises(AttestationError):
        attestor.attest(foreign, url=URL, revision_hash=REV, extractor_version=VERSION)
    attestor.attest(fetch, url=URL, revision_hash=REV, extractor_version=VERSION)
    with pytest.raises(AttestationError):
        attestor.attest(fetch, url=URL, revision_hash=REV, extractor_version=VERSION)


def test_a_closed_attestor_neither_signs_nor_verifies_and_forgets_its_key():
    attestor = open_attempt_attestor(_identity())
    signed = _signed(attestor)
    attestor.close()
    assert not attestor.is_open and attestor._key == b""
    assert not attestor.verify(signed, url=URL, revision_hash=REV, extractor_version=VERSION)
    with pytest.raises(AttestationError):
        attestor.record_fetch(URL)


def test_attestors_and_attestations_cannot_be_built_copied_pickled_or_shown():
    with pytest.raises(TypeError):
        ObservationAttestor(_identity(), issuer=object())
    attestor = open_attempt_attestor(_identity())
    signed = _signed(attestor)
    for thing in (attestor, signed, attestor.record_fetch(URL)):
        with pytest.raises(TypeError):
            pickle.dumps(thing)
        with pytest.raises(TypeError):
            copy.deepcopy(thing)
        with pytest.raises(TypeError):
            copy.copy(thing)
    shown = repr(attestor) + repr(signed)
    assert attestor._key.hex() not in shown
    assert signed.fetch_id not in shown and signed.tag.hex() not in shown


# --- who may open, sign and verify -------------------------------------------------------


def _calls(name: str) -> set[str]:
    found = set()
    for path in (ROOT / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if called == name:
                    found.add(str(path.relative_to(ROOT)))
    return found


def test_attestors_are_opened_only_by_orchestration_and_used_only_where_intended():
    assert _calls("open_attempt_attestor") == {"app/services/company_people.py"}
    assert _calls("ObservationAttestor") == {"app/domain/people_attestation.py"}
    assert _calls("record_fetch") == {"app/services/first_party_people.py"}
    assert _calls("attest") == {"app/services/first_party_people.py"}
    verifiers = {
        path for path in _calls("verify") if "attestor.verify(" in (ROOT / path).read_text()
    }
    assert verifiers == {"app/db/people_ingest.py"}


def test_the_tag_binds_every_field_not_only_the_per_attempt_key():
    """Defense in depth: even under one key, changing any bound field
    changes the tag (the fetch table and per-attempt key also refuse these)."""
    attestor = open_attempt_attestor(_identity())
    base = ("https://acme.test/team", REV, VERSION, "f" * 32)
    tag = attestor._tag(*base)
    for i, changed in enumerate(("https://acme.test/about", rev("r2"), "v2", "e" * 32)):
        assert attestor._tag(*base[:i], changed, *base[i + 1 :]) != tag
    for field_name in ("run_id", "claim_attempt", "lease_epoch"):
        value = getattr(attestor.identity, field_name)
        bumped = uuid.UUID(int=value.int + 1) if field_name == "run_id" else value + 1
        attestor.identity = replace(_identity(), **{field_name: bumped})
        assert attestor._tag(*base) != tag
        attestor.identity = _identity()
