"""Service-to-service authentication (A-03; PR #8 Stage 5,
docs/people/DESIGN.md sections 11.1 and 22.3).

Two halves. Here: the contract a verifier must meet (`ServiceTokenVerifier`:
check the signature and decode), and the claims policy every verified token
must then pass (`authorize_claims`: issuer and the subjects it may assert,
audience, timing, lifetime, caller allow-list and scope). In
app/core/service_auth_keys.py: the Ed25519 JWT verifier and the binding
built from configured public keys, which app.main installs at startup.

Nothing installed means `get_service_auth()` returns None and every route
that depends on `require_service_caller` answers `503
service_auth_unavailable` before it reads a header, touches the database or
starts anything. There is deliberately no other way in: no setting,
environment variable, ENV value, peer address or header admits a request
without a verified token. This module reads no configuration at all."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from fastapi import Depends, Request

from app.core.errors import AppError

SOURCING_AUDIENCE = "inroad-sourcing"
MAX_TOKEN_CHARS = 8192
# Service names double as quota keys, so they are a closed, boring alphabet.
_SERVICE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_BEARER = re.compile(r"^Bearer ([A-Za-z0-9._~+/=-]+)$", re.IGNORECASE)


class ServiceScope(StrEnum):
    ADMIN_READ = "admin:read"
    ADMIN_WRITE = "admin:write"
    PEOPLE_COLLECT = "people:collect"
    PEOPLE_READ = "people:read"
    RESEARCH_COLLECT = "research:collect"
    RESEARCH_READ = "research:read"
    SIGNALS_COLLECT = "signals:collect"
    SIGNALS_READ = "signals:read"


class InvalidServiceTokenError(Exception):
    """The verifier could not establish the token's signature or decode it.
    Carries no token content."""


@dataclass(frozen=True)
class ServiceTokenClaims:
    """What a verified token asserts. `subject` is the calling service."""

    issuer: str
    audience: tuple[str, ...]
    subject: str
    scopes: frozenset[str]
    expires_at: datetime
    not_before: datetime | None = None
    issued_at: datetime | None = None
    # jti, for audit only. Never authorizes anything.
    token_id: str | None = None


class ServiceTokenVerifier(Protocol):
    def verify(self, token: str) -> ServiceTokenClaims:
        """Check the signature against the issuer's keys and decode the
        claims; raise InvalidServiceTokenError otherwise. Claims policy is
        not the verifier's job - authorize_claims applies it."""
        ...


@dataclass(frozen=True)
class TrustedIssuer:
    """An issuer beyond the primary one, and the only subjects it may assert."""

    issuer: str
    subjects: frozenset[str]


@dataclass(frozen=True)
class ServiceAuthPolicy:
    issuer: str
    audience: str = SOURCING_AUDIENCE
    leeway: timedelta = timedelta(seconds=30)
    # A service token is short-lived; a long one is refused outright.
    max_lifetime: timedelta = timedelta(minutes=15)
    # Subjects the primary issuer may assert. None leaves the per-route
    # allow-list as the only subject check.
    subjects: frozenset[str] | None = None
    additional_issuers: tuple[TrustedIssuer, ...] = ()

    def __post_init__(self) -> None:
        if not self.issuer or not self.audience:
            raise ValueError("issuer and audience are required")
        if not timedelta(0) <= self.leeway <= timedelta(minutes=2):
            raise ValueError("leeway must be between 0 and 2 minutes")
        if not timedelta(0) < self.max_lifetime <= timedelta(minutes=15):
            raise ValueError("max_lifetime must be positive and at most 15 minutes")
        names = [self.issuer, *(extra.issuer for extra in self.additional_issuers)]
        if len(set(names)) != len(names) or not all(names):
            raise ValueError("issuers must be distinct and non-empty")

    def is_trusted(self, issuer: str, subject: str) -> bool:
        if issuer == self.issuer:
            return self.subjects is None or subject in self.subjects
        return any(
            extra.issuer == issuer and subject in extra.subjects
            for extra in self.additional_issuers
        )


@dataclass(frozen=True)
class ServiceAuthBinding:
    verifier: ServiceTokenVerifier
    policy: ServiceAuthPolicy
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class ServiceCaller:
    """The authenticated calling service, for authorization, audit and
    quota. Never a person."""

    service: str
    scope: ServiceScope


class ServiceAuthFailure(StrEnum):
    UNAVAILABLE = "service_auth_unavailable"
    MISSING_TOKEN = "missing_service_token"
    INVALID_TOKEN = "invalid_service_token"
    CALLER_NOT_AUTHORIZED = "caller_not_authorized"
    INSUFFICIENT_SCOPE = "insufficient_scope"


_FAILURES: dict[ServiceAuthFailure, tuple[int, str]] = {
    ServiceAuthFailure.UNAVAILABLE: (503, "Service authentication is not available."),
    ServiceAuthFailure.MISSING_TOKEN: (401, "A service token is required."),
    ServiceAuthFailure.INVALID_TOKEN: (401, "The service token is not valid."),
    ServiceAuthFailure.CALLER_NOT_AUTHORIZED: (403, "This service is not authorized."),
    ServiceAuthFailure.INSUFFICIENT_SCOPE: (403, "The service token lacks the required scope."),
}


def auth_error(failure: ServiceAuthFailure) -> AppError:
    """Fixed codes and messages: nothing from the token or request."""
    status, message = _FAILURES[failure]
    return AppError(failure.value, message, status_code=status)


def _aware(value: datetime | None) -> bool:
    return value is None or (value.tzinfo is not None and value.utcoffset() is not None)


def authorize_claims(
    claims: ServiceTokenClaims,
    *,
    policy: ServiceAuthPolicy,
    scope: ServiceScope,
    allowed_services: Collection[str],
    now: datetime,
) -> ServiceCaller:
    """Every check a verified token must pass. Anything unexpected about the
    token itself is 401; a valid token for the wrong caller or scope is
    403."""
    invalid = auth_error(ServiceAuthFailure.INVALID_TOKEN)
    if not all(_aware(v) for v in (claims.expires_at, claims.not_before, claims.issued_at, now)):
        raise invalid
    if not policy.is_trusted(claims.issuer, claims.subject):
        raise invalid
    if policy.audience not in claims.audience:
        raise invalid
    if now >= claims.expires_at + policy.leeway:
        raise invalid
    if claims.not_before is not None and now + policy.leeway < claims.not_before:
        raise invalid
    if claims.issued_at is not None and claims.issued_at > now + policy.leeway:
        raise invalid
    # Without iat the lifetime cannot be bounded from below: measure it from
    # now, so a token that only expires far in the future is still refused.
    started = claims.issued_at or claims.not_before or now
    if claims.expires_at - started > policy.max_lifetime:
        raise invalid
    if not _SERVICE_NAME.match(claims.subject):
        raise invalid
    if claims.subject not in allowed_services:
        raise auth_error(ServiceAuthFailure.CALLER_NOT_AUTHORIZED)
    if scope.value not in claims.scopes:
        raise auth_error(ServiceAuthFailure.INSUFFICIENT_SCOPE)
    return ServiceCaller(service=claims.subject, scope=scope)


_installed: ServiceAuthBinding | None = None


def install_service_auth(binding: ServiceAuthBinding | None) -> None:
    """Called once at startup with the binding built from configured keys,
    or None when none are configured. Only code in the process can call it."""
    global _installed
    _installed = binding


def get_service_auth() -> ServiceAuthBinding | None:
    """None unless a binding was installed: that is the fail-closed default.
    Tests override this dependency."""
    return _installed


def bearer_token(request: Request) -> str:
    headers = request.headers.getlist("authorization")
    if not headers:
        raise auth_error(ServiceAuthFailure.MISSING_TOKEN)
    if len(headers) != 1 or len(headers[0]) > MAX_TOKEN_CHARS + 7:
        raise auth_error(ServiceAuthFailure.INVALID_TOKEN)
    match = _BEARER.match(headers[0])
    if match is None:
        raise auth_error(ServiceAuthFailure.INVALID_TOKEN)
    return match.group(1)


def require_service_caller(
    scope: ServiceScope, allowed_services: Callable[[], Collection[str]]
) -> Callable[..., Awaitable[ServiceCaller]]:
    """A dependency authenticating the caller for `scope`. Order matters:
    no binding -> 503 before anything else is looked at."""

    async def dependency(
        request: Request, binding: ServiceAuthBinding | None = Depends(get_service_auth)
    ) -> ServiceCaller:
        if binding is None:
            raise auth_error(ServiceAuthFailure.UNAVAILABLE)
        token = bearer_token(request)
        try:
            claims = binding.verifier.verify(token)
        except InvalidServiceTokenError:
            raise auth_error(ServiceAuthFailure.INVALID_TOKEN) from None
        except Exception:
            # A broken verifier (key fetch failed, a bug) authenticates no
            # one, and its exception text - which may quote the token - is
            # not logged.
            raise auth_error(ServiceAuthFailure.UNAVAILABLE) from None
        caller = authorize_claims(
            claims,
            policy=binding.policy,
            scope=scope,
            allowed_services=allowed_services(),
            now=binding.clock(),
        )
        request.state.service_caller = caller.service  # for audit logging
        request.state.service_token_id = claims.token_id
        return caller

    return dependency
