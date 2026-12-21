"""Ranking a company's evidence, as pure rules.

Sourcing orders what it holds; it does not judge fit to a person (location
rules, seniority and the rest are inroad-api's Stage B). The score only puts
the strongest evidence first: a real opening, then a hiring post, then
funding, with more on top for several kinds of evidence, matching keywords,
the person's own country and recency.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.pipelines.job_seeker.core.evidence import EvidenceIn, EvidenceType, Tier, tokens

TIER_POINTS: dict[Tier, int] = {
    Tier.OPEN_ROLE: 100,
    Tier.LIKELY_HIRING: 60,
    Tier.EARLY_SIGNAL: 25,
}
MULTIPLE_KINDS_BONUS = 15
HOME_COUNTRY_BONUS = 10
RECENCY_BONUS = 10
RECENCY_DAYS = 90
KEYWORD_POINTS = 5
KEYWORD_CAP = 15

TIER_ORDER: dict[Tier, int] = {Tier.OPEN_ROLE: 0, Tier.LIKELY_HIRING: 1, Tier.EARLY_SIGNAL: 2}


@dataclass(frozen=True)
class Ranked:
    domain: str
    score: float
    tier: Tier
    evidence: tuple[EvidenceIn, ...]


def _best_tier(evidence: list[EvidenceIn]) -> Tier:
    return min((e.tier for e in evidence), key=TIER_ORDER.__getitem__)


def _recency(evidence: list[EvidenceIn], now: datetime) -> float:
    dated = [e.event_at or e.observed_at for e in evidence]
    newest = max(dated)
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=now.tzinfo)
    age = max(0.0, (now - newest).total_seconds() / 86400)
    return RECENCY_BONUS * max(0.0, 1.0 - age / RECENCY_DAYS)


def score(
    evidence: list[EvidenceIn],
    *,
    keywords: tuple[str, ...],
    home_country: str | None,
    now: datetime,
) -> float:
    total = float(TIER_POINTS[_best_tier(evidence)])
    if len({e.evidence_type for e in evidence}) > 1:
        total += MULTIPLE_KINDS_BONUS
    wanted = {word for keyword in keywords for word in tokens(keyword)}
    if wanted:
        seen: set[str] = set()
        for e in evidence:
            if e.evidence_type is not EvidenceType.FUNDING:
                seen.update(wanted & set(e.role_tokens))
        total += min(KEYWORD_CAP, KEYWORD_POINTS * len(seen))
    if home_country and any(home_country in e.countries for e in evidence):
        total += HOME_COUNTRY_BONUS
    return total + _recency(evidence, now)


def rank(
    groups: dict[str, list[EvidenceIn]],
    *,
    keywords: tuple[str, ...],
    home_country: str | None,
    now: datetime,
) -> list[Ranked]:
    """Companies, best first. Ties keep a stable order (the domain)."""
    ranked = [
        Ranked(
            domain=domain,
            score=score(evidence, keywords=keywords, home_country=home_country, now=now),
            tier=_best_tier(evidence),
            evidence=tuple(sorted(evidence, key=lambda e: (TIER_ORDER[e.tier], -_stamp(e)))),
        )
        for domain, evidence in groups.items()
        if evidence
    ]
    ranked.sort(key=lambda r: (-r.score, r.domain))
    return ranked


def _stamp(e: EvidenceIn) -> float:
    when = e.event_at or e.observed_at
    return when.timestamp()
