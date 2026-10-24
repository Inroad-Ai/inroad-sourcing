"""Attempt-scoped attestation of qualifying page observations (D21,
docs/people/DESIGN.md section 25). Pure: stdlib only.

A qualifying page observation (D20) is absence evidence: two of them can
retire a person as `no_longer_listed`. Persistence cannot see an HTTP
response, so it must not take "this page was fetched in this attempt" on
the caller's word. Instead:

1. Orchestration opens one ObservationAttestor per collection attempt
   (run id, claim attempt, lease epoch). It holds a fresh random key in
   process memory only; closing it (always, when the attempt ends) wipes
   the key, and a closed attestor neither signs nor verifies.
2. The provider calls `record_fetch(url)` when a first-party response
   arrives for a revalidated URL - each call is a unique fetch identity -
   and, after assembly, `attest(...)` for each confidently and fully parsed
   page of a recorded fetch. One attestation per fetch.
3. apply_people_batch verifies each complete page's attestation with the
   attestor of the attempt it writes under; a page without a valid one
   records no observation. Each fetch identity verifies once.

The tag is HMAC-SHA256 under a key derived for one purpose, over a
canonical, length-prefixed encoding of: purpose, canonical page URL,
revision hash, extractor version, run id, claim attempt, lease epoch and
fetch id. It cannot be moved to another page, revision, version, run,
attempt, epoch or fetch, and no other attempt's attestor holds the key.

What this is not: protection against code running inside this process.
Anything holding the attestor can sign. The boundary is that the
supported persistence API cannot be satisfied by constructing a batch or
acquiring a lease; only `open_attempt_attestor` makes one, and a test pins
its single call site (app/services/company_people.py), the signing call
sites (app/services/first_party_people.py) and the verifying one
(app/db/people_ingest.py).

Keys, tags and fetch ids are never persisted, logged or reported: their
reprs are redacted and none of them can be pickled or copied."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, NoReturn
from uuid import UUID

_SCHEME = "inroad.people.attestation.v1"
_ISSUED = object()


class AttestationPurpose(StrEnum):
    PAGE_OBSERVATION = "page_observation"


class AttestationError(Exception):
    """An attestor was asked to do something it must refuse (closed, a fetch
    it did not record, a second attestation for one fetch)."""


def _not_serializable(self: object, *_: Any) -> NoReturn:
    raise TypeError(f"{type(self).__name__} is never copied, pickled or persisted")


@dataclass(frozen=True)
class AttemptIdentity:
    run_id: UUID
    claim_attempt: int
    lease_epoch: int

    def __post_init__(self) -> None:
        if self.claim_attempt < 1 or self.lease_epoch < 1:
            raise ValueError("claim attempt and lease epoch start at 1")


@dataclass(frozen=True, eq=False)
class FetchRecord:
    """One completed first-party fetch, as recorded by the attestor."""

    url: str
    fetch_id: str = field(repr=False)

    def __repr__(self) -> str:
        return "FetchRecord(<redacted>)"

    __reduce__ = __reduce_ex__ = __copy__ = __deepcopy__ = _not_serializable


@dataclass(frozen=True, eq=False)
class PageAttestation:
    """Opaque; only the attestor that issued it can check it."""

    fetch_id: str = field(repr=False)
    tag: bytes = field(repr=False)

    def __repr__(self) -> str:
        return "PageAttestation(<redacted>)"

    __reduce__ = __reduce_ex__ = __copy__ = __deepcopy__ = _not_serializable


def _encode(*parts: str) -> bytes:
    out = bytearray()
    for part in parts:
        data = part.encode("utf-8")
        out += len(data).to_bytes(4, "big") + data
    return bytes(out)


class ObservationAttestor:
    __slots__ = ("identity", "_key", "_fetches", "_attested", "_consumed", "_open")

    def __init__(self, identity: AttemptIdentity, *, issuer: object) -> None:
        if issuer is not _ISSUED:
            raise TypeError("an ObservationAttestor is only opened by open_attempt_attestor")
        self.identity = identity
        master = secrets.token_bytes(32)
        self._key = hmac.new(
            master,
            _encode(_SCHEME, "key", AttestationPurpose.PAGE_OBSERVATION.value),
            hashlib.sha256,
        ).digest()
        self._fetches: dict[str, str] = {}
        self._attested: set[str] = set()
        self._consumed: set[str] = set()
        self._open = True

    def __repr__(self) -> str:
        return f"ObservationAttestor({self.identity!r}, open={self._open})"

    __reduce__ = __reduce_ex__ = __copy__ = __deepcopy__ = _not_serializable

    @property
    def is_open(self) -> bool:
        return self._open

    def close(self) -> None:
        self._open = False
        self._key = b""
        self._fetches.clear()
        self._attested.clear()
        self._consumed.clear()

    # --- the provider ------------------------------------------------------------------

    def record_fetch(self, url: str) -> FetchRecord:
        """A first-party response for `url` (canonical, revalidated) arrived
        in this attempt. Each call is a new, unique fetch identity."""
        self._require_open()
        fetch_id = secrets.token_hex(16)
        self._fetches[fetch_id] = url
        return FetchRecord(url=url, fetch_id=fetch_id)

    def attest(
        self, fetch: FetchRecord, *, url: str, revision_hash: str, extractor_version: str
    ) -> PageAttestation:
        """For a page confidently and fully parsed from that fetch."""
        self._require_open()
        if self._fetches.get(fetch.fetch_id) != url or fetch.url != url:
            raise AttestationError("not a fetch of this page recorded in this attempt")
        if fetch.fetch_id in self._attested:
            raise AttestationError("a fetch is attested once")
        self._attested.add(fetch.fetch_id)
        return PageAttestation(
            fetch_id=fetch.fetch_id,
            tag=self._tag(url, revision_hash, extractor_version, fetch.fetch_id),
        )

    # --- persistence --------------------------------------------------------------------

    def verify(
        self,
        attestation: PageAttestation | None,
        *,
        url: str,
        revision_hash: str,
        extractor_version: str,
    ) -> bool:
        """True once per fetch identity, for the exact page it was issued for."""
        if not self._open or not isinstance(attestation, PageAttestation):
            return False
        fetch_id = attestation.fetch_id
        if self._fetches.get(fetch_id) != url or fetch_id in self._consumed:
            return False
        expected = self._tag(url, revision_hash, extractor_version, fetch_id)
        if not hmac.compare_digest(attestation.tag, expected):
            return False
        self._consumed.add(fetch_id)
        return True

    # ------------------------------------------------------------------------------------

    def _require_open(self) -> None:
        if not self._open:
            raise AttestationError("the attempt's attestor is closed")

    def _tag(self, url: str, revision_hash: str, extractor_version: str, fetch_id: str) -> bytes:
        identity = self.identity
        message = _encode(
            _SCHEME,
            AttestationPurpose.PAGE_OBSERVATION.value,
            url,
            revision_hash,
            extractor_version,
            str(identity.run_id),
            str(identity.claim_attempt),
            str(identity.lease_epoch),
            fetch_id,
        )
        return hmac.new(self._key, message, hashlib.sha256).digest()


def open_attempt_attestor(identity: AttemptIdentity) -> ObservationAttestor:
    """Orchestration only (one call site, pinned by a test): one attestor per
    claimed, leased collection attempt; the caller closes it when the
    attempt ends."""
    return ObservationAttestor(identity, issuer=_ISSUED)
