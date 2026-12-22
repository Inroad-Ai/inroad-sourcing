"""Verifies service tokens, which are Ed25519-signed JWTs checked against public keys from
configuration (SERVICE_AUTH_TRUSTED_ISSUERS), never against a key a token
points at. app.main builds the binding at startup and installs it into
app.core.service_auth; with nothing configured there is no binding and every
authenticated route answers 503.

Configuration is a JSON list; the first entry is the primary issuer:

    [{"issuer": "inroad-api", "subjects": ["inroad-api"],
      "keys": {"<kid>": "<base64url raw 32-byte Ed25519 public key>"}}]
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.core.service_auth import (
    MAX_TOKEN_CHARS,
    InvalidServiceTokenError,
    ServiceAuthBinding,
    ServiceAuthPolicy,
    ServiceTokenClaims,
    TrustedIssuer,
)

ALGORITHM = "EdDSA"
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_KID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_KEYS_PER_ISSUER = 4
_MAX_SCOPES = 16
# Headers that name a key or extension the verifier would be expected to
# honour. Keys come from configuration only.
_REFUSED_HEADERS = frozenset({"jku", "jwk", "x5u", "x5c", "x5t", "x5t#S256", "crit"})
# 2**40 seconds is year ~36800: anything larger is not a timestamp.
_MAX_TIMESTAMP = 2**40


class ServiceAuthSettingsError(RuntimeError):
    """Refuse to start. Never carries a key or the configuration text."""


@dataclass(frozen=True)
class IssuerKeys:
    issuer: str
    subjects: frozenset[str]
    keys: Mapping[str, Ed25519PublicKey]


def _public_key(encoded: Any) -> Ed25519PublicKey:
    if not isinstance(encoded, str):
        raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: key must be a string")
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (binascii.Error, ValueError):
        raise ServiceAuthSettingsError(
            "SERVICE_AUTH_TRUSTED_ISSUERS: key is not base64url"
        ) from None
    if len(raw) != 32:
        raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: key is not 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def parse_trusted_issuers(text: str) -> tuple[IssuerKeys, ...]:
    """Empty means not configured. Anything present but malformed refuses."""
    if not text.strip():
        return ()
    try:
        entries = json.loads(text)
    except ValueError:
        raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: not JSON") from None
    if not isinstance(entries, list) or not entries:
        raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: must be a non-empty list")
    parsed: list[IssuerKeys] = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"issuer", "subjects", "keys"}:
            raise ServiceAuthSettingsError(
                "SERVICE_AUTH_TRUSTED_ISSUERS: each entry needs exactly issuer, subjects, keys"
            )
        issuer, subjects, keys = entry["issuer"], entry["subjects"], entry["keys"]
        if not isinstance(issuer, str) or not _NAME.match(issuer):
            raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: bad issuer name")
        if (
            not isinstance(subjects, list)
            or not subjects
            or not all(isinstance(s, str) and _NAME.match(s) for s in subjects)
        ):
            raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: bad subjects")
        if not isinstance(keys, dict) or not 1 <= len(keys) <= _MAX_KEYS_PER_ISSUER:
            raise ServiceAuthSettingsError(
                f"SERVICE_AUTH_TRUSTED_ISSUERS: 1 to {_MAX_KEYS_PER_ISSUER} keys per issuer"
            )
        if not all(isinstance(kid, str) and _KID.match(kid) for kid in keys):
            raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: bad key id")
        parsed.append(
            IssuerKeys(
                issuer=issuer,
                subjects=frozenset(subjects),
                keys={kid: _public_key(value) for kid, value in keys.items()},
            )
        )
    if len({entry.issuer for entry in parsed}) != len(parsed):
        raise ServiceAuthSettingsError("SERVICE_AUTH_TRUSTED_ISSUERS: duplicate issuer")
    return tuple(parsed)


def _timestamp(payload: dict[str, Any], name: str, *, required: bool) -> datetime | None:
    value = payload.get(name)
    if value is None and not required:
        return None
    # bool is an int subclass; a float or string is not a NumericDate here.
    if type(value) is not int or not 0 <= value < _MAX_TIMESTAMP:
        raise InvalidServiceTokenError("bad timestamp")
    return datetime.fromtimestamp(value, UTC)


def _claims(payload: dict[str, Any]) -> ServiceTokenClaims:
    issuer, subject, scope = payload.get("iss"), payload.get("sub"), payload.get("scope")
    if not (isinstance(issuer, str) and isinstance(subject, str) and isinstance(scope, str)):
        raise InvalidServiceTokenError("missing claims")
    if not (issuer and subject and scope):
        raise InvalidServiceTokenError("missing claims")
    audience = payload.get("aud")
    audiences = [audience] if isinstance(audience, str) else audience
    if not isinstance(audiences, list) or not audiences:
        raise InvalidServiceTokenError("bad audience")
    if not all(isinstance(value, str) and value for value in audiences):
        raise InvalidServiceTokenError("bad audience")
    scopes = scope.split(" ")
    if len(scopes) > _MAX_SCOPES or not all(scopes):
        raise InvalidServiceTokenError("bad scope")
    token_id = payload.get("jti")
    if token_id is not None and (not isinstance(token_id, str) or not 0 < len(token_id) <= 128):
        raise InvalidServiceTokenError("bad jti")
    expires_at = _timestamp(payload, "exp", required=True)
    assert expires_at is not None
    return ServiceTokenClaims(
        issuer=issuer,
        audience=tuple(audiences),
        subject=subject,
        scopes=frozenset(scopes),
        expires_at=expires_at,
        not_before=_timestamp(payload, "nbf", required=False),
        issued_at=_timestamp(payload, "iat", required=True),
        token_id=token_id,
    )


class Ed25519ServiceTokenVerifier:
    """Signature and structure only. Issuer trust, subjects, audience,
    timing, lifetime and scope are authorize_claims's, with the injected
    clock, so PyJWT's own time and audience checks are switched off."""

    def __init__(self, issuers: tuple[IssuerKeys, ...]) -> None:
        self._keys = {entry.issuer: dict(entry.keys) for entry in issuers}

    def verify(self, token: str) -> ServiceTokenClaims:
        if len(token) > MAX_TOKEN_CHARS:
            raise InvalidServiceTokenError("too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise InvalidServiceTokenError("malformed") from None
        if header.get("alg") != ALGORITHM or header.get("typ", "JWT") != "JWT":
            raise InvalidServiceTokenError("algorithm")
        if _REFUSED_HEADERS & header.keys():
            raise InvalidServiceTokenError("header")
        kid = header.get("kid")
        if not isinstance(kid, str) or not _KID.match(kid):
            raise InvalidServiceTokenError("kid")
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            raise InvalidServiceTokenError("malformed") from None
        issuer = unverified.get("iss")
        key = self._keys.get(issuer, {}).get(kid) if isinstance(issuer, str) else None
        if key is None:
            raise InvalidServiceTokenError("unknown key")
        try:
            payload = jwt.decode(
                token,
                key=key,
                algorithms=[ALGORITHM],
                options={
                    "verify_signature": True,
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_iat": False,
                    "verify_aud": False,
                    "verify_iss": False,
                    "verify_sub": False,
                    "verify_jti": False,
                    "require": [],
                },
            )
        except jwt.PyJWTError:
            raise InvalidServiceTokenError("signature") from None
        return _claims(payload)


def build_binding(trusted_issuers: str) -> ServiceAuthBinding | None:
    issuers = parse_trusted_issuers(trusted_issuers)
    if not issuers:
        return None
    primary, *others = issuers
    policy = ServiceAuthPolicy(
        issuer=primary.issuer,
        subjects=primary.subjects,
        additional_issuers=tuple(TrustedIssuer(o.issuer, o.subjects) for o in others),
    )
    return ServiceAuthBinding(verifier=Ed25519ServiceTokenVerifier(issuers), policy=policy)
