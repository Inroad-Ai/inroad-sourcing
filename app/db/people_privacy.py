"""Erasure, opt-out and retention calls (PR #8, D16/D18/D19). Thin wrappers
over the SECURITY DEFINER functions - all deleting happens inside them, as
the table owner, with foreign keys enforced. These run on an operator or
retention connection (gate P2), never the application's. None commit.

Erasure is two calls because the database never holds the HMAC key:
1. people_erase_preview returns every identifier of every directly
   matched person (person key, emails, profile URLs);
2. people_erase gets the request's own identifiers plus those derived
   ones, each with its HMAC under the active key, and - under the
   exclusive people write lock - re-matches, refuses if any derived
   identifier is missing (a channel added since the preview), deletes
   child-first, inserts the suppressions and completes the request, all
   in one transaction. A completed request replayed with the same keys
   returns its recorded counts and changes nothing.

Errors are reduced to PeopleDbErrorCode; no identifier is ever logged."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Boolean, Integer, Text, Uuid

from app.db.people_errors import PeopleDbErrorCode, classify_people_db_error
from app.domain.people_acceptance import classify_profile_link
from app.domain.people_keys import email_value_key, name_key, name_key_form
from app.domain.people_suppression import Keyring, SuppressionKind, SuppressionOrigin
from app.utils.domain import is_valid_domain, normalize_domain

MAX_ERASE_ATTEMPTS = 3


class PeopleErasureError(Exception):
    """An erasure call failed. Carries a code and SQLSTATE only."""

    def __init__(self, code: PeopleDbErrorCode, sqlstate: str | None = None) -> None:
        super().__init__(code.value)
        self.code = code
        self.sqlstate = sqlstate


@dataclass(frozen=True)
class ErasureIdentifier:
    """One thing a request names. `db_value` is what the database matches
    on; `hmac_fields` is what the suppression key is computed from. Build
    with the constructors - they normalize, and refuse without echoing."""

    kind: SuppressionKind
    db_domain: str | None
    db_value: str
    hmac_fields: tuple[str, ...]

    @classmethod
    def person(cls, domain: str, name: str) -> ErasureIdentifier:
        normalized = _domain(domain)
        key = name_key(name)
        return cls(SuppressionKind.PERSON, normalized, key, (normalized, key))

    @classmethod
    def person_any_domain(cls, name: str) -> ErasureIdentifier:
        return cls(SuppressionKind.PERSON_ANY_DOMAIN, None, name_key(name), (name_key_form(name),))

    @classmethod
    def email(cls, address: str) -> ErasureIdentifier:
        value = email_value_key(address)
        if value is None:
            raise ValueError("not a plain email address")
        return cls(SuppressionKind.EMAIL, None, value, (value,))

    @classmethod
    def profile(cls, url: str) -> ErasureIdentifier:
        decision = classify_profile_link(url)
        if decision.value_key is None:
            raise ValueError("not an allow-listed profile URL")
        return cls(SuppressionKind.PROFILE, None, decision.value_key, (decision.value_key,))

    @classmethod
    def domain(cls, domain: str) -> ErasureIdentifier:
        return cls(SuppressionKind.DOMAIN, None, _domain(domain), ())

    @property
    def match_key(self) -> tuple[str, str | None, str]:
        return (self.kind.value, self.db_domain, self.db_value)


def _domain(raw: str) -> str:
    normalized = normalize_domain(raw)
    if not is_valid_domain(normalized):
        raise ValueError("not a valid domain")
    return normalized


class ErasureStatus(StrEnum):
    RECEIVED = "received"
    COMPLETED = "completed"


@dataclass(frozen=True)
class ErasureResult:
    persons_deleted: int
    affiliations_deleted: int
    roles_deleted: int
    channels_deleted: int
    evidence_deleted: int
    absences_deleted: int
    revisions_deleted: int
    pages_deleted: int
    suppressions_added: int
    replayed: bool


@dataclass(frozen=True)
class PurgeResult:
    evidence_deleted: int
    roles_deleted: int
    channels_deleted: int
    affiliations_deleted: int
    absences_deleted: int
    persons_deleted: int
    revisions_deleted: int
    pages_deleted: int
    attempts_deleted: int
    states_deleted: int
    runs_deleted: int
    more_remaining: bool

    @property
    def total(self) -> int:
        return sum(value for value in vars(self).values() if isinstance(value, int))


async def _call(db: AsyncSession, statement, params: dict) -> list:
    try:
        async with db.begin_nested():
            return list((await db.execute(statement, params)).mappings())
    except DBAPIError as exc:
        code, sqlstate = classify_people_db_error(exc)
        raise PeopleErasureError(code, sqlstate) from None


async def register_erasure(
    db: AsyncSession, *, request_id: UUID, request_ref: str
) -> ErasureStatus:
    rows = await _call(
        db,
        text("SELECT sourcing.people_erase_register(:id, :ref) AS status"),
        {"id": request_id, "ref": request_ref},
    )
    return ErasureStatus(rows[0]["status"])


_PREVIEW = text(
    "SELECT person_id, kind, domain, value FROM sourcing.people_erase_preview("
    ":kinds, :domains, :values)"
).bindparams(
    bindparam("kinds", type_=ARRAY(Text)),
    bindparam("domains", type_=ARRAY(Text)),
    bindparam("values", type_=ARRAY(Text)),
)

_ERASE = text(
    "SELECT * FROM sourcing.people_erase(:request_id, :origin, :kinds, :domains, :values, "
    ":hmacs, :versions, :subjects, :derived)"
).bindparams(
    bindparam("kinds", type_=ARRAY(Text)),
    bindparam("domains", type_=ARRAY(Text)),
    bindparam("values", type_=ARRAY(Text)),
    bindparam("hmacs", type_=ARRAY(Text)),
    bindparam("versions", type_=ARRAY(Integer)),
    bindparam("subjects", type_=ARRAY(Uuid)),
    bindparam("derived", type_=ARRAY(Boolean)),
)


async def preview_erasure(
    db: AsyncSession, identifiers: list[ErasureIdentifier]
) -> dict[UUID, list[ErasureIdentifier]]:
    """Everything that must be suppressed for each directly matched person."""
    rows = await _call(
        db,
        _PREVIEW,
        {
            "kinds": [item.kind.value for item in identifiers],
            "domains": [item.db_domain for item in identifiers],
            "values": [item.db_value for item in identifiers],
        },
    )
    derived: dict[UUID, list[ErasureIdentifier]] = defaultdict(list)
    for row in rows:
        kind = SuppressionKind(row["kind"])
        if kind is SuppressionKind.PERSON:
            fields: tuple[str, ...] = (row["domain"], row["value"])
        else:
            fields = (row["value"],)
        derived[row["person_id"]].append(
            ErasureIdentifier(kind, row["domain"], row["value"], fields)
        )
    return derived


async def erase(
    db: AsyncSession,
    *,
    request_id: UUID,
    identifiers: list[ErasureIdentifier],
    keyring: Keyring,
    origin: SuppressionOrigin = SuppressionOrigin.ERASURE_REQUEST,
) -> ErasureResult:
    """Execute a registered request. Retries (from a fresh preview) only
    when a derived identifier appeared between preview and erase."""
    if not identifiers:
        raise ValueError("an erasure names at least one identifier")
    for attempt in range(MAX_ERASE_ATTEMPTS):
        derived = await preview_erasure(db, identifiers)
        params = _erase_params(request_id, identifiers, derived, keyring, origin)
        try:
            rows = await _call(db, _ERASE, params)
        except PeopleErasureError as exc:
            if (
                exc.code is PeopleDbErrorCode.DERIVED_KEYS_MISSING
                and attempt + 1 < MAX_ERASE_ATTEMPTS
            ):
                continue
            raise
        return ErasureResult(**rows[0])
    raise PeopleErasureError(PeopleDbErrorCode.DERIVED_KEYS_MISSING)


def _erase_params(
    request_id: UUID,
    supplied: list[ErasureIdentifier],
    derived: dict[UUID, list[ErasureIdentifier]],
    keyring: Keyring,
    origin: SuppressionOrigin,
) -> dict:
    # One subject id per matched person, shared by all of its keys; a
    # supplied identifier that matched nobody is its own subject.
    subject_of: dict[tuple[str, str | None, str], UUID] = {}
    for found in derived.values():
        subject = uuid.uuid4()
        for item in found:
            subject_of.setdefault(item.match_key, subject)
    entries: dict[tuple[str, str | None, str], tuple[ErasureIdentifier, bool]] = {}
    for item in supplied:
        entries[item.match_key] = (item, False)
    for found in derived.values():
        for item in found:
            entries.setdefault(item.match_key, (item, True))

    params: dict[str, list] = {
        key: []
        for key in ("kinds", "domains", "values", "hmacs", "versions", "subjects", "derived")
    }
    version = keyring.active.version
    for match_key, (item, is_derived) in sorted(entries.items(), key=lambda kv: str(kv[0])):
        params["kinds"].append(item.kind.value)
        params["domains"].append(item.db_domain)
        params["values"].append(item.db_value)
        if item.kind is SuppressionKind.DOMAIN:
            params["hmacs"].append(None)
            params["versions"].append(None)
            params["subjects"].append(None)
        else:
            params["hmacs"].append(keyring.mac(item.kind, item.hmac_fields, version=version))
            params["versions"].append(version)
            params["subjects"].append(subject_of.get(match_key) or uuid.uuid4())
        params["derived"].append(is_derived)
    return {"request_id": request_id, "origin": origin.value, **params}


async def purge(db: AsyncSession, *, limit: int = 1000) -> PurgeResult:
    """One bounded retention chunk. Repeat (committing between calls) until
    `more_remaining` is false; an interrupted chunk rolls back whole and the
    next call simply does it again."""
    rows = await _call(db, text("SELECT * FROM sourcing.people_purge(:limit)"), {"limit": limit})
    return PurgeResult(**rows[0])


async def retention_overdue(db: AsyncSession) -> dict[str, int]:
    rows = await _call(
        db, text("SELECT row_class, overdue FROM sourcing.people_retention_overdue()"), {}
    )
    return {row["row_class"]: int(row["overdue"]) for row in rows}
