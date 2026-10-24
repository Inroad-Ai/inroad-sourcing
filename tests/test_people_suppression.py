"""Suppression keys (DESIGN.md 8.2, D18): canonical encoding, purpose
separation, every retained key version checked, fail closed on anything
missing, additive rekeying and checked retirement."""

from __future__ import annotations

import hashlib
import hmac
import random
import struct
import uuid

import pytest

from app.domain.people_keys import CanonicalEncodingError, name_key, name_key_form
from app.domain.people_suppression import (
    HMAC_KINDS,
    KeyringError,
    SubjectIdentifiers,
    SuppressionKey,
    SuppressionKind,
    SuppressionSet,
    SuppressionUnavailableError,
    derive_erasure_identifiers,
    domain_key,
    encode_message,
    lookup_keys,
    matched_kinds,
    retirable_versions,
    write_key,
)
from tests.people_helpers import TEST_KEY_V1, TEST_KEY_V2, TEST_KEY_V3, b64, keyring

K = SuppressionKind
RING = keyring((1, "verify", TEST_KEY_V1), (2, "active", TEST_KEY_V2))
JANE = name_key("Jane Doe")


def _lp(value: str) -> bytes:
    data = value.encode()
    return struct.pack(">I", len(data)) + data


def _reference_mac(master: bytes, purpose: str, fields: tuple[str, ...]) -> str:
    """Independent implementation of the documented format."""
    subkey = hmac.new(
        master, b"inroad.people.suppression.subkey" + _lp(purpose), hashlib.sha256
    ).digest()
    message = b"inroad.people.suppression" + b"\x01" + _lp(purpose)
    message += b"".join(_lp(field) for field in fields)
    return hmac.new(subkey, message, hashlib.sha256).hexdigest()


# --- golden vectors ------------------------------------------------------------

GOLDEN = [
    (
        K.PERSON,
        ("acme.com", JANE),
        1,
        "2a01722dd25f1096d2bac7055f14064ed1ff97b4574358b092e7de0605e54068",
    ),
    (
        K.EMAIL,
        ("jane@acme.com",),
        1,
        "3465283827fe9a63b44a1728794a7a2b6995ca2ece2a838be5a9a6b24d3341bb",
    ),
    (
        K.EMAIL,
        ("jane@acme.com",),
        2,
        "04e91df9274408ea89951cc8890687068cca4d1f19df3a861a1da4a02853f9d4",
    ),
    (
        K.PROFILE,
        ("https://linkedin.com/in/jane-doe",),
        1,
        "89e0018c8c1a68bb02f2e9054b271043b3ff3bcc3bbe3f8cc0840f504e925d4b",
    ),
    (
        K.PERSON_ANY_DOMAIN,
        ("jane doe",),
        1,
        "9999ec2044c821fa47e394fc8506b904a13ef0d48ac350c60d6aad9e72668a59",
    ),
]


@pytest.mark.parametrize(("kind", "fields", "version", "expected"), GOLDEN)
def test_hmac_golden_vectors(kind, fields, version, expected):
    assert RING.mac(kind, fields, version=version) == expected
    master = {1: TEST_KEY_V1, 2: TEST_KEY_V2}[version]
    assert _reference_mac(master, kind.value, fields) == expected


def test_message_encoding_is_length_prefixed():
    message = encode_message(K.EMAIL, ("jane@acme.com",))
    assert message == b"inroad.people.suppression\x01" + _lp("email") + _lp("jane@acme.com")
    a = encode_message(K.PERSON, ("acme.com", "ab"))
    b = encode_message(K.PERSON, ("acme.coma", "b"))
    assert a != b


def test_encoding_refuses_non_canonical_fields_and_wrong_arity():
    with pytest.raises(CanonicalEncodingError):
        encode_message(K.EMAIL, ("jane​@acme.com",))
    with pytest.raises(CanonicalEncodingError):
        encode_message(K.EMAIL, ("",))
    with pytest.raises(ValueError):
        encode_message(K.PERSON, ("acme.com",))
    with pytest.raises(ValueError):
        encode_message(K.DOMAIN, ("acme.com",))


# --- purpose separation --------------------------------------------------------


def test_same_value_under_different_purposes_never_collides():
    value = "jane doe"
    macs = {
        RING.mac(kind, (value,), version=2) for kind in (K.EMAIL, K.PROFILE, K.PERSON_ANY_DOMAIN)
    }
    assert len(macs) == 3


def test_an_email_suppression_cannot_match_a_person_or_profile():
    email_only = SuppressionSet(
        macs=frozenset(
            (key.kind, key.key_version, key.key_hmac)
            for key in lookup_keys(K.EMAIL, ("jane doe",), RING)
        )
    )
    subject = SubjectIdentifiers(
        domain="acme.com",
        name_key=JANE,
        name_key_form="jane doe",
        profile_value_keys=("jane doe",),
    )
    assert matched_kinds(subject, email_only, RING) == frozenset()


def test_purpose_separation_also_holds_at_the_subkey_layer():
    """Even with the purpose label removed from the message, a different
    subkey per purpose keeps macs apart."""
    message = b"same message"
    subkeys = {
        hmac.new(
            TEST_KEY_V2, b"inroad.people.suppression.subkey" + _lp(kind.value), hashlib.sha256
        ).digest()
        for kind in HMAC_KINDS
    }
    assert len({hmac.new(key, message, hashlib.sha256).digest() for key in subkeys}) == len(
        HMAC_KINDS
    )


def test_domain_suppression_is_plaintext_and_separate():
    key = domain_key("https://WWW.Acme.com/about")
    assert key == SuppressionKey(K.DOMAIN, domain="acme.com")
    subject = SubjectIdentifiers(domain="acme.com", name_key=JANE, name_key_form="jane doe")
    assert matched_kinds(subject, SuppressionSet(domains=frozenset({"acme.com"})), RING) == {
        K.DOMAIN
    }
    other = SubjectIdentifiers(domain="globex.com", name_key=JANE, name_key_form="jane doe")
    assert matched_kinds(other, SuppressionSet(domains=frozenset({"acme.com"})), RING) == set()
    with pytest.raises(ValueError):
        domain_key("not a domain")


# --- key versions --------------------------------------------------------------


def _ledger(*keys: SuppressionKey) -> SuppressionSet:
    return SuppressionSet(macs=frozenset((k.kind, k.key_version, k.key_hmac) for k in keys))


def test_suppression_written_under_old_version_still_matches_after_rotation():
    old_ring = keyring((1, "active", TEST_KEY_V1))
    stored = write_key(K.EMAIL, ("jane@acme.com",), old_ring)
    assert stored.key_version == 1
    rotated = keyring((1, "verify", TEST_KEY_V1), (2, "active", TEST_KEY_V2))
    subject = SubjectIdentifiers(
        domain="acme.com",
        name_key=JANE,
        name_key_form="jane doe",
        email_value_keys=("jane@acme.com",),
    )
    assert matched_kinds(subject, _ledger(stored), rotated) == {K.EMAIL}


def test_suppression_across_three_versions():
    ring = keyring(
        (1, "verify", TEST_KEY_V1), (2, "verify", TEST_KEY_V2), (3, "active", TEST_KEY_V3)
    )
    subject = SubjectIdentifiers(domain="acme.com", name_key=JANE, name_key_form="jane doe")
    for version, master in ((1, TEST_KEY_V1), (2, TEST_KEY_V2), (3, TEST_KEY_V3)):
        stored = write_key(K.PERSON, ("acme.com", JANE), keyring((version, "active", master)))
        assert matched_kinds(subject, _ledger(stored), ring) == {K.PERSON}


def test_new_rows_use_the_active_version_only():
    assert write_key(K.EMAIL, ("jane@acme.com",), RING).key_version == 2
    assert [k.key_version for k in lookup_keys(K.EMAIL, ("jane@acme.com",), RING)] == [1, 2]


def test_missing_required_version_fails_closed():
    rotated_too_far = keyring((2, "active", TEST_KEY_V2))
    with pytest.raises(SuppressionUnavailableError) as raised:
        rotated_too_far.require_versions({1, 2})
    assert raised.value.code is KeyringError.MISSING_VERSION
    rotated_too_far.require_versions({2})
    with pytest.raises(SuppressionUnavailableError):
        rotated_too_far.mac(K.EMAIL, ("jane@acme.com",), version=1)


@pytest.mark.parametrize(
    ("spec", "code"),
    [
        ("", KeyringError.MALFORMED),
        ("1:active", KeyringError.MALFORMED),
        ("0:active:" + b64(TEST_KEY_V1), KeyringError.MALFORMED),
        ("x:active:" + b64(TEST_KEY_V1), KeyringError.MALFORMED),
        ("1:primary:" + b64(TEST_KEY_V1), KeyringError.MALFORMED),
        ("1:active:not base64!", KeyringError.MALFORMED),
        ("1:active:" + b64(b"short"), KeyringError.SHORT_KEY),
        (
            f"1:active:{b64(TEST_KEY_V1)},1:verify:{b64(TEST_KEY_V2)}",
            KeyringError.DUPLICATE_VERSION,
        ),
        ("1:verify:" + b64(TEST_KEY_V1), KeyringError.NO_ACTIVE),
        (f"1:active:{b64(TEST_KEY_V1)},2:active:{b64(TEST_KEY_V2)}", KeyringError.MULTIPLE_ACTIVE),
        (f"1:active:{b64(TEST_KEY_V1)},2:verify:{b64(TEST_KEY_V2)}", KeyringError.ROLLBACK),
    ],
)
def test_keyring_parse_fails_closed(spec, code):
    from app.domain.people_suppression import Keyring

    with pytest.raises(SuppressionUnavailableError) as raised:
        Keyring.parse(spec)
    assert raised.value.code is code


def test_key_material_never_appears_in_repr_or_errors():
    text = repr(RING) + repr(RING.active)
    for key in (TEST_KEY_V1, TEST_KEY_V2):
        assert key.hex() not in text and b64(key) not in text
    with pytest.raises(SuppressionUnavailableError) as raised:
        keyring((1, "active", b"tiny-secret-value-padded-0000000"[:20]))
    assert "tiny" not in str(raised.value)


# --- erasure derivation and retirement -----------------------------------------


def test_erasure_derives_secondary_keys_but_never_any_domain():
    subject = SubjectIdentifiers(
        domain="acme.com",
        name_key=JANE,
        name_key_form="jane doe",
        email_value_keys=("jane@acme.com",),
        profile_value_keys=("https://linkedin.com/in/jane-doe",),
    )
    derived = derive_erasure_identifiers(subject)
    assert (K.PERSON, ("acme.com", JANE)) in derived
    assert (K.EMAIL, ("jane@acme.com",)) in derived
    assert (K.PROFILE, ("https://linkedin.com/in/jane-doe",)) in derived
    assert all(kind is not K.PERSON_ANY_DOMAIN for kind, _ in derived)


def test_person_matched_by_email_cannot_return_by_name():
    """Erase by email; the derived person key then blocks the same person
    re-collected without the email."""
    subject = SubjectIdentifiers(
        domain="acme.com", name_key=JANE, name_key_form="jane doe", email_value_keys=("j@acme.com",)
    )
    ledger = _ledger(*(write_key(k, f, RING) for k, f in derive_erasure_identifiers(subject)))
    recollected = SubjectIdentifiers(domain="acme.com", name_key=JANE, name_key_form="jane doe")
    assert K.PERSON in matched_kinds(recollected, ledger, RING)


def test_retirement_requires_every_subject_rekeyed():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert retirable_versions([(a, 1), (b, 1), (a, 2)], RING) == frozenset()
    assert retirable_versions([(a, 1), (b, 1), (a, 2), (b, 2)], RING) == {1}
    assert retirable_versions([], RING) == {1}


def test_active_version_is_never_retirable_and_newer_must_be_in_keyring():
    a = uuid.uuid4()
    assert 2 not in retirable_versions([(a, 2)], RING)
    # A "newer" row under a version no longer in the keyring does not count.
    assert retirable_versions([(a, 1), (a, 9)], RING) == frozenset()


def test_randomized_suppression_never_misses_and_never_crosses_purpose():
    rng = random.Random(18)
    ring = keyring(
        (1, "verify", TEST_KEY_V1), (2, "verify", TEST_KEY_V2), (3, "active", TEST_KEY_V3)
    )
    masters = {1: TEST_KEY_V1, 2: TEST_KEY_V2, 3: TEST_KEY_V3}
    for _ in range(200):
        email = f"user{rng.randint(0, 50)}@acme.com"
        other = f"user{rng.randint(51, 99)}@acme.com"
        version = rng.choice([1, 2, 3])
        stored = write_key(K.EMAIL, (email,), keyring((version, "active", masters[version])))
        ledger = _ledger(stored)
        hit = SubjectIdentifiers("acme.com", JANE, "jane doe", email_value_keys=(email,))
        miss = SubjectIdentifiers("acme.com", JANE, "jane doe", (other,), (email,))
        assert matched_kinds(hit, ledger, ring) == {K.EMAIL}
        assert matched_kinds(miss, ledger, ring) == frozenset()


def test_name_key_form_inputs_match_display_variants():
    ledger = _ledger(write_key(K.PERSON_ANY_DOMAIN, (name_key_form("José Núñez"),), RING))
    subject = SubjectIdentifiers("globex.com", name_key("JOSE NUNEZ"), name_key_form("JOSE NUNEZ"))
    assert matched_kinds(subject, ledger, RING) == {K.PERSON_ANY_DOMAIN}
