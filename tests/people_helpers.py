"""Shared builders for the pure people-domain tests. Every name here is
invented; no real person's data appears in any people fixture."""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime

from app.domain.people import EvidenceRef, ExtractionMethod
from app.domain.people_suppression import Keyring

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)

# Fixed, public test keys - never real key material.
TEST_KEY_V1 = bytes(range(32))
TEST_KEY_V2 = bytes(range(32, 64))
TEST_KEY_V3 = bytes(range(64, 96))


def b64(key: bytes) -> str:
    return base64.b64encode(key).decode()


def keyring(*entries: tuple[int, str, bytes]) -> Keyring:
    return Keyring.parse(",".join(f"{v}:{status}:{b64(key)}" for v, status, key in entries))


def rev(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def evidence(
    page: str = "https://acme.com/team",
    revision: str = "r1",
    excerpt: str = "Jane Doe - Head of Engineering",
    method: ExtractionMethod = ExtractionMethod.REPEATED_CARD,
) -> EvidenceRef:
    return EvidenceRef(
        page_url=page,
        revision_hash=rev(revision),
        method=method,
        extractor_version="v1",
        excerpt=excerpt,
    )
