"""Suppression keys for people data (PR #8, D18). Pure. See
docs/people/DESIGN.md section 8.2.

A suppression says "never collect or serve this again". Person, email and
profile suppressions are stored only as HMACs; a domain suppression is
plaintext (a company, not a person). The key material is injected (a
Keyring parsed from a value the caller supplies) - this module never
reads the environment, and nothing here can print a key (`repr` hides it).

Format, fixed by golden vectors in the tests:
- message = b"inroad.people.suppression" || 0x01 || lp(purpose) || lp(f1) || ...
- subkey_v(purpose) = HMAC-SHA256(master_v, b"inroad.people.suppression.subkey" || lp(purpose))
- mac = HMAC-SHA256(subkey_v(purpose), message), full 32 bytes, hex
where lp() is a 4-byte big-endian length then UTF-8 bytes. Purpose is
separated twice - in the message and by subkey - so an email that happens
to equal a name form can never match a person suppression.

Fail closed: a keyring that does not parse cleanly, has no single active
version, or lacks a version the ledger uses, is refused with
SuppressionUnavailableError. A suppression we cannot compute is never
treated as "not suppressed"."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID

from app.domain.people import is_key_hex
from app.domain.people_keys import encode_fields, length_prefixed
from app.utils.domain import is_valid_domain, normalize_domain

MESSAGE_LABEL = b"inroad.people.suppression"
SUBKEY_LABEL = b"inroad.people.suppression.subkey"
FORMAT_VERSION = b"\x01"
MIN_KEY_BYTES = 32


class SuppressionKind(StrEnum):
    DOMAIN = "domain"
    PERSON = "person"
    PERSON_ANY_DOMAIN = "person_any_domain"
    EMAIL = "email"
    PROFILE = "profile"


HMAC_KINDS: frozenset[SuppressionKind] = frozenset(SuppressionKind) - {SuppressionKind.DOMAIN}

# How many fields each HMAC purpose takes, all already in canonical key
# form: person = (domain, name_key); person_any_domain = (name key form);
# email = (email value_key); profile = (profile value_key).
_ARITY: dict[SuppressionKind, int] = {
    SuppressionKind.PERSON: 2,
    SuppressionKind.PERSON_ANY_DOMAIN: 1,
    SuppressionKind.EMAIL: 1,
    SuppressionKind.PROFILE: 1,
}


class SuppressionOrigin(StrEnum):
    OPT_OUT = "opt_out"
    ERASURE_REQUEST = "erasure_request"
    DOMAIN_OPT_OUT = "domain_opt_out"


class KeyStatus(StrEnum):
    ACTIVE = "active"  # used to write new suppressions, and to match
    VERIFY = "verify"  # retained only to match existing rows


class KeyringError(StrEnum):
    ABSENT = "absent"  # no keyring configured at all
    MALFORMED = "malformed"
    DUPLICATE_VERSION = "duplicate_version"
    SHORT_KEY = "short_key"
    NO_ACTIVE = "no_active"
    MULTIPLE_ACTIVE = "multiple_active"
    ROLLBACK = "rollback"
    MISSING_VERSION = "missing_version"


class SuppressionUnavailableError(Exception):
    """Suppression cannot be evaluated safely, so nothing may be collected
    or served (run error `suppression_unavailable`). Carries a code only -
    never key material or the offending entry."""

    def __init__(self, code: KeyringError) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class KeyVersion:
    version: int
    status: KeyStatus
    key: bytes = field(repr=False)

    def __repr__(self) -> str:
        return f"KeyVersion(version={self.version}, status={self.status.value})"


def _subkey(master: bytes, kind: SuppressionKind) -> bytes:
    return hmac.new(master, SUBKEY_LABEL + length_prefixed(kind.value), hashlib.sha256).digest()


def encode_message(kind: SuppressionKind, fields: Sequence[str]) -> bytes:
    if kind not in HMAC_KINDS:
        raise ValueError("domain suppressions are plaintext, not HMACs")
    if len(fields) != _ARITY[kind]:
        raise ValueError(f"{kind.value} takes {_ARITY[kind]} field(s)")
    return MESSAGE_LABEL + FORMAT_VERSION + length_prefixed(kind.value) + encode_fields(fields)


class Keyring:
    """Versioned HMAC keys. Parse with Keyring.parse(spec) where spec is
    comma-separated `<version>:<active|verify>:<base64 key>` entries."""

    def __init__(self, versions: Iterable[KeyVersion]) -> None:
        by_version: dict[int, KeyVersion] = {}
        for entry in versions:
            if entry.version in by_version:
                raise SuppressionUnavailableError(KeyringError.DUPLICATE_VERSION)
            if len(entry.key) < MIN_KEY_BYTES:
                raise SuppressionUnavailableError(KeyringError.SHORT_KEY)
            by_version[entry.version] = entry
        active = [entry for entry in by_version.values() if entry.status is KeyStatus.ACTIVE]
        if not active:
            raise SuppressionUnavailableError(KeyringError.NO_ACTIVE)
        if len(active) > 1:
            raise SuppressionUnavailableError(KeyringError.MULTIPLE_ACTIVE)
        if any(version > active[0].version for version in by_version):
            # A verify-only version newer than the active one means the
            # deployment rolled back: rows under the newer key could still
            # match, but new rows would be written under an older key.
            raise SuppressionUnavailableError(KeyringError.ROLLBACK)
        self._versions = dict(sorted(by_version.items()))
        self.active = active[0]

    @classmethod
    def parse(cls, spec: str) -> Keyring:
        entries: list[KeyVersion] = []
        for raw in spec.split(","):
            parts = raw.strip().split(":")
            if len(parts) != 3:
                raise SuppressionUnavailableError(KeyringError.MALFORMED)
            version_text, status_text, key_text = parts
            if not version_text.isdigit() or int(version_text) <= 0:
                raise SuppressionUnavailableError(KeyringError.MALFORMED)
            try:
                status = KeyStatus(status_text)
                key = base64.b64decode(key_text, validate=True)
            except (ValueError, binascii.Error):
                raise SuppressionUnavailableError(KeyringError.MALFORMED) from None
            entries.append(KeyVersion(int(version_text), status, key))
        return cls(entries)

    def __repr__(self) -> str:
        return f"Keyring(versions={list(self._versions)}, active={self.active.version})"

    @property
    def versions(self) -> tuple[int, ...]:
        return tuple(self._versions)

    def require_versions(self, versions_in_use: Collection[int]) -> None:
        """Fail closed unless every key version present in the ledger can be
        computed. Called before any collection or read."""
        if any(version not in self._versions for version in versions_in_use):
            raise SuppressionUnavailableError(KeyringError.MISSING_VERSION)

    def mac(self, kind: SuppressionKind, fields: Sequence[str], *, version: int) -> str:
        try:
            master = self._versions[version].key
        except KeyError:
            raise SuppressionUnavailableError(KeyringError.MISSING_VERSION) from None
        message = encode_message(kind, fields)
        return hmac.new(_subkey(master, kind), message, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class SuppressionKey:
    """One ledger lookup key. HMAC kinds carry (key_hmac, key_version); the
    domain kind carries the plaintext normalized domain."""

    kind: SuppressionKind
    key_hmac: str | None = None
    key_version: int | None = None
    domain: str | None = None

    def __post_init__(self) -> None:
        if self.kind is SuppressionKind.DOMAIN:
            if self.domain is None or self.key_hmac is not None or self.key_version is not None:
                raise ValueError("a domain suppression is plaintext only")
        elif (
            self.domain is not None
            or self.key_hmac is None
            or not is_key_hex(self.key_hmac)
            or self.key_version is None
        ):
            raise ValueError("an HMAC suppression needs a hex mac and a version")


def domain_key(domain: str) -> SuppressionKey:
    normalized = normalize_domain(domain)
    if not is_valid_domain(normalized):
        raise ValueError("not a valid domain")
    return SuppressionKey(SuppressionKind.DOMAIN, domain=normalized)


def lookup_keys(
    kind: SuppressionKind, fields: Sequence[str], keyring: Keyring
) -> tuple[SuppressionKey, ...]:
    """The keys to look up for one subject: one per retained version, so a
    suppression written under any version still matches after rotation."""
    return tuple(
        SuppressionKey(kind, keyring.mac(kind, fields, version=version), version)
        for version in keyring.versions
    )


def write_key(kind: SuppressionKind, fields: Sequence[str], keyring: Keyring) -> SuppressionKey:
    """The key to store for a new suppression: active version only."""
    version = keyring.active.version
    return SuppressionKey(kind, keyring.mac(kind, fields, version=version), version)


@dataclass(frozen=True)
class SuppressionSet:
    """The ledger rows relevant to one check, as loaded by persistence."""

    domains: frozenset[str] = frozenset()
    macs: frozenset[tuple[SuppressionKind, int, str]] = frozenset()

    def contains(self, key: SuppressionKey) -> bool:
        if key.kind is SuppressionKind.DOMAIN:
            return key.domain in self.domains
        assert key.key_version is not None and key.key_hmac is not None
        return (key.kind, key.key_version, key.key_hmac) in self.macs


@dataclass(frozen=True)
class SubjectIdentifiers:
    """Everything one candidate could be suppressed by, in canonical key
    forms (people_keys). No display values."""

    domain: str
    name_key: str
    name_key_form: str
    email_value_keys: tuple[str, ...] = ()
    profile_value_keys: tuple[str, ...] = ()

    def hmac_subjects(self) -> list[tuple[SuppressionKind, tuple[str, ...]]]:
        subjects: list[tuple[SuppressionKind, tuple[str, ...]]] = [
            (SuppressionKind.PERSON, (self.domain, self.name_key)),
            (SuppressionKind.PERSON_ANY_DOMAIN, (self.name_key_form,)),
        ]
        subjects += [(SuppressionKind.EMAIL, (value,)) for value in self.email_value_keys]
        subjects += [(SuppressionKind.PROFILE, (value,)) for value in self.profile_value_keys]
        return subjects


def matched_kinds(
    subject: SubjectIdentifiers, suppressions: SuppressionSet, keyring: Keyring
) -> frozenset[SuppressionKind]:
    """Which suppression kinds match this subject, under any retained key
    version. Non-empty means: drop the whole subject."""
    matched: set[SuppressionKind] = set()
    if suppressions.contains(domain_key(subject.domain)):
        matched.add(SuppressionKind.DOMAIN)
    for kind, fields in subject.hmac_subjects():
        if any(suppressions.contains(key) for key in lookup_keys(kind, fields, keyring)):
            matched.add(kind)
    return frozenset(matched)


def derive_erasure_identifiers(
    subject: SubjectIdentifiers,
) -> list[tuple[SuppressionKind, tuple[str, ...]]]:
    """Everything an erasure must suppress for a matched person, so they
    cannot come back by another path: their person key, every email and
    every profile URL found on their rows. person_any_domain is added only
    when the request explicitly asks for it (it over-suppresses namesakes),
    never derived."""
    derived: list[tuple[SuppressionKind, tuple[str, ...]]] = [
        (SuppressionKind.PERSON, (subject.domain, subject.name_key))
    ]
    derived += [(SuppressionKind.EMAIL, (value,)) for value in subject.email_value_keys]
    derived += [(SuppressionKind.PROFILE, (value,)) for value in subject.profile_value_keys]
    return derived


def retirable_versions(rows: Iterable[tuple[UUID, int]], keyring: Keyring) -> frozenset[int]:
    """Key versions that can be dropped from the keyring without making any
    subject collectable again: a non-active version qualifies only if every
    subject with a row under it also has a row under a newer version that
    is still in the keyring. `rows` is (subject_id, key_version) from the
    ledger. Destroying the key material additionally waits for backups
    (gate P9) - that is not decidable here."""
    versions_by_subject: dict[UUID, set[int]] = defaultdict(set)
    for subject_id, version in rows:
        versions_by_subject[subject_id].add(version)
    retirable: set[int] = set()
    for version in keyring.versions:
        if version == keyring.active.version:
            continue
        holders = [found for found in versions_by_subject.values() if version in found]
        if all(
            any(other > version and other in keyring.versions for other in found)
            for found in holders
        ):
            retirable.add(version)
    return frozenset(retirable)
