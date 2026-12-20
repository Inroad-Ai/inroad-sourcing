"""Turning what sourcing already stores into evidence, as pure rules. A row of
an open posting or of a hiring or funding signal in; a piece of evidence out,
or None when it should not be in the index."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

from app.pipelines.job_seeker.core.evidence import (
    MAX_EXCERPT_CHARS,
    EvidenceIn,
    EvidenceType,
    countries_of,
    tokens,
)
from app.utils.countries import country_code

SIGNAL_TYPES: dict[str, EvidenceType] = {
    "hiring_announcement": EvidenceType.HIRING_POST,
    "funding": EvidenceType.FUNDING,
}
ACTIVE = "active"


def posting_evidence(row: Mapping[str, Any]) -> EvidenceIn | None:
    """An open posting on a board tied to one proven domain. `row` carries the
    posting's columns plus `domain` and the board's `provider`."""
    domain = str(row.get("domain") or "").strip().lower()
    title = " ".join(str(row.get("title") or "").split())
    if not domain or not title:
        return None
    locations = tuple(str(p) for p in (row.get("locations") or ()) if str(p).strip())
    return EvidenceIn(
        domain=domain,
        evidence_type=EvidenceType.OPEN_ROLE,
        source=f"ats:{row['provider']}",
        external_ref=str(row["id"]),
        title=title,
        url=row.get("source_url"),
        observed_at=row["last_seen_at"],
        role_tokens=tokens(title),
        countries=countries_of(row.get("country"), *locations),
        locations=locations,
        workplace_type=row.get("workplace_type"),
        event_at=row.get("posted_at"),
    )


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def signal_evidence(
    row: Mapping[str, Any], *, countries: tuple[str, ...] = ()
) -> EvidenceIn | None:
    """An active hiring or funding signal. Others (and invalidated ones) are
    not evidence: the caller expires what it had for them."""
    kind = SIGNAL_TYPES.get(str(row.get("signal_type")))
    domain = str(row.get("domain") or "").strip().lower()
    if kind is None or row.get("lifecycle_status") != ACTIVE or not domain:
        return None
    title = " ".join(str(row.get("title") or "").split())
    if not title:
        return None
    description = " ".join(str(row.get("description") or "").split())
    day = row.get("event_date")
    event_at = _midnight(day) if isinstance(day, date) else row.get("first_observed_at")
    return EvidenceIn(
        domain=domain,
        evidence_type=kind,
        source=f"signal:{row['provider']}",
        external_ref=str(row["id"]),
        title=title,
        url=row.get("normalized_url"),
        observed_at=row["last_observed_at"],
        excerpt=description[:MAX_EXCERPT_CHARS] or None,
        # A hiring post is matched to a role by what it says; a funding round
        # says nothing about roles, so it never matches one on its own.
        role_tokens=tokens(f"{title} {description}") if kind is EvidenceType.HIRING_POST else (),
        countries=tuple(dict.fromkeys((*countries, *header_countries(title)))),
        workplace_type=header_workplace(title) if kind is EvidenceType.HIRING_POST else None,
        event_at=event_at,
    )


# Bare short codes in a header are read only when they cannot be a role or a
# US state: "ML" is Mali to the country table, "CA" is Canada.
_SHORT_PLACES = {"US": "US", "USA": "US", "UK": "GB", "UAE": "AE"}
_PARTS = re.compile(r"\s*(?:/|;|\bor\b|&)\s*", re.IGNORECASE)
_INSIDE = re.compile(r"\(([^()]*)\)")


def _places(segment: str) -> list[str]:
    inner = [p for m in _INSIDE.findall(segment) for p in re.split(r",|\bor\b", m)]
    return [p.strip() for p in (*_PARTS.split(_INSIDE.sub(" ", segment)), *inner) if p.strip()]


def header_countries(title: str) -> tuple[str, ...]:
    """Countries a pipe-separated hiring header names ("Acme | Engineer |
    London, UK | REMOTE (US)"). The first segment is the company and is never
    read; a header with no pipes says nothing here."""
    segments = title.split("|")[1:]
    found: dict[str, None] = {}
    for segment in segments:
        if "http" in segment.lower():
            continue
        for place in _places(segment):
            code = _SHORT_PLACES.get(place.upper()) if len(place) <= 3 else country_code(place)
            if code:
                found.setdefault(code, None)
    return tuple(found)


_REMOTE = re.compile(r"\bremote\b", re.IGNORECASE)
_ONSITE = re.compile(r"\bon-?site\b|\bin[- ]office\b", re.IGNORECASE)
_HYBRID = re.compile(r"\bhybrid\b", re.IGNORECASE)


def header_workplace(title: str) -> str | None:
    """remote, onsite or hybrid when a header names exactly one of them."""
    named = [
        kind
        for kind, pattern in (("remote", _REMOTE), ("onsite", _ONSITE), ("hybrid", _HYBRID))
        if pattern.search(title)
    ]
    return named[0] if len(named) == 1 else None
