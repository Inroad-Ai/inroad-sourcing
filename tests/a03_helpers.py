"""Real Ed25519 service tokens for tests, signed the way inroad-api's
app/core/service_tokens.py signs them, plus an in-memory stand-in for the
Redis quota script. Lives under tests/; nothing in app/ imports it."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class Issuer:
    __test__ = False

    def __init__(self, name: str = "inroad-api", kid: str = "k-1") -> None:
        self.name = name
        self.kid = kid
        self.key = Ed25519PrivateKey.generate()

    @property
    def public_b64(self) -> str:
        return b64(self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))

    def entry(self, subjects: list[str] | None = None, keys: dict[str, str] | None = None) -> dict:
        return {
            "issuer": self.name,
            "subjects": subjects or [self.name],
            "keys": keys or {self.kid: self.public_b64},
        }

    def token(
        self,
        scope: str = "research:collect",
        *,
        now: datetime | None = None,
        lifetime: timedelta = timedelta(minutes=2),
        issuer: str | None = None,
        subject: str | None = None,
        audience: Any = "inroad-sourcing",
        not_before: datetime | None = None,
        kid: str | None = None,
        headers: dict[str, Any] | None = None,
        drop: tuple[str, ...] = (),
        claims: dict[str, Any] | None = None,
        key: Ed25519PrivateKey | None = None,  # gitleaks:allow (type annotation)
    ) -> str:
        now = now or datetime.now(UTC)
        payload: dict[str, Any] = {
            "iss": issuer or self.name,
            "sub": subject or self.name,
            "aud": audience,
            "scope": scope,
            "iat": int(now.timestamp()),
            "nbf": int((not_before or now).timestamp()),
            "exp": int((now + lifetime).timestamp()),
            "jti": "test-jti",
            **(claims or {}),
        }
        for name in drop:
            payload.pop(name, None)
        header = {"kid": kid if kid is not None else self.kid, "typ": "JWT", **(headers or {})}
        if header.get("kid") is None:
            header.pop("kid")
        return jwt.encode(payload, key or self.key, algorithm="EdDSA", headers=header)


def trusted(*entries: dict) -> str:
    return json.dumps(list(entries))


class MemoryRedis:
    """Enough of Redis for app.core.caller_quota's script: INCR plus a
    window expiry, keyed exactly as the real script keys it."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, key: str, window_ms: int) -> list[int]:
        self.counts[key] = self.counts.get(key, 0) + 1
        return [self.counts[key], int(window_ms)]


class BrokenRedis:
    async def eval(self, *args: Any) -> list[int]:
        raise ConnectionError("redis is down")
