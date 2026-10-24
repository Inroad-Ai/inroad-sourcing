"""A test-only stand-in for A-03, used through FastAPI dependency overrides.

It lives under tests/ and nothing in app/ imports it, so no deployment
setting can enable it (a test asserts that). Tokens are
`t1.<base64url claims json>.<hmac-sha256 hex>` under an in-memory key: a
forged or tampered token fails the signature check exactly as a real
verifier would, and everything after the signature - issuer, audience,
timing, caller allow-list, scope - is the production authorize_claims."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.service_auth import (
    SOURCING_AUDIENCE,
    InvalidServiceTokenError,
    ServiceAuthBinding,
    ServiceAuthPolicy,
    ServiceTokenClaims,
)

ISSUER = "https://a03.test"
COLLECT = "people:collect"
READ = "people:read"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class TestTokenAuthority:
    __test__ = False  # not a pytest class

    def __init__(self, now: datetime | None = None) -> None:
        self.key = secrets.token_bytes(32)
        self.now = now or datetime.now(UTC)

    def token(
        self,
        service: str = "inroad-api",
        scopes: tuple[str, ...] = (COLLECT, READ),
        *,
        issuer: str = ISSUER,
        audience: str | list[str] = SOURCING_AUDIENCE,
        lifetime: timedelta = timedelta(minutes=5),
        issued_at: datetime | None = None,
        not_before: datetime | None = None,
        key: bytes | None = None,
        **extra: Any,
    ) -> str:
        iat = issued_at or self.now
        claims: dict[str, Any] = {
            "iss": issuer,
            "aud": audience,
            "sub": service,
            "scope": " ".join(scopes),
            "iat": int(iat.timestamp()),
            "exp": int((iat + lifetime).timestamp()),
            **extra,
        }
        if not_before is not None:
            claims["nbf"] = int(not_before.timestamp())
        body = _b64(json.dumps(claims).encode())
        signature = hmac.new(key or self.key, f"t1.{body}".encode(), hashlib.sha256).hexdigest()
        return f"t1.{body}.{signature}"

    def verify(self, token: str) -> ServiceTokenClaims:
        try:
            version, body, signature = token.split(".")
            expected = hmac.new(self.key, f"t1.{body}".encode(), hashlib.sha256).hexdigest()
            if version != "t1" or not hmac.compare_digest(signature, expected):
                raise InvalidServiceTokenError("bad signature")
            claims = json.loads(_unb64(body))
            audience = claims["aud"]
            return ServiceTokenClaims(
                issuer=claims["iss"],
                audience=tuple(audience if isinstance(audience, list) else [audience]),
                subject=claims["sub"],
                scopes=frozenset(claims["scope"].split()),
                expires_at=datetime.fromtimestamp(claims["exp"], UTC),
                not_before=datetime.fromtimestamp(claims["nbf"], UTC) if "nbf" in claims else None,
                issued_at=datetime.fromtimestamp(claims["iat"], UTC) if "iat" in claims else None,
            )
        except InvalidServiceTokenError:
            raise
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise InvalidServiceTokenError("malformed") from exc

    def binding(self) -> ServiceAuthBinding:
        return ServiceAuthBinding(
            verifier=self, policy=ServiceAuthPolicy(issuer=ISSUER), clock=lambda: self.now
        )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def allow_research_caller(overrides: dict, service: str = "inroad-api") -> None:
    """For tests of the research run lifecycle, not of authentication: the
    route sees an already-authenticated caller with quota to spare."""
    from app.api import company_research
    from app.core.service_auth import ServiceCaller, ServiceScope

    overrides[company_research.collect_access] = lambda: ServiceCaller(
        service, ServiceScope.RESEARCH_COLLECT
    )
    overrides[company_research.read_access] = lambda: ServiceCaller(
        service, ServiceScope.RESEARCH_READ
    )
