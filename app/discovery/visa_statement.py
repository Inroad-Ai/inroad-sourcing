"""What a posting says about visa sponsorship and relocation. Pure and
deterministic: a phrase match with negation, never a guess. "Not stated" is
the answer whenever the text does not say it plainly."""

from __future__ import annotations

import re
from enum import StrEnum


class Statement(StrEnum):
    OFFERED = "offered"
    NOT_OFFERED = "not_offered"
    NOT_STATED = "not_stated"


_VISA = re.compile(
    r"visa[\s-]*(?:sponsorship|sponsor(?:ed|s)?|support|assistance)"
    r"|sponsor(?:ship)?\s+(?:a\s+|your\s+)?(?:work\s+)?visas?"
    r"|work\s+(?:permit|authori[sz]ation)\s+(?:sponsorship|support)",
    re.I,
)
# The line NHS adverts carry when they do sponsor. "Skilled Worker
# sponsorship" alone is not an offer: it is as often a rule or a refusal.
_NHS_OFFER = re.compile(
    r"applications\s+from\s+job\s+seekers\s+who\s+require\s+(?:current\s+)?skilled\s+worker\s+"
    r"sponsorship[^.]{0,60}\bare\s+welcome",
    re.I,
)
# Refusals that never say "visa": plain "sponsorship" is too common a word to
# read as an offer, but refused beside a job it can only mean this.
_CANNOT = (
    r"(?:unable|not\s+able|no\s+longer(?:\s+be)?\s+able|cannot|can\s?not|can't|won't|will\s+not"
    r"|do\s+not|don't|does\s+not|doesn't)"
)
_REFUSAL = re.compile(
    rf"\b{_CANNOT}\s+(?:currently\s+)?(?:to\s+)?(?:offer|provide|give|support|accept)\s+(?:\w+\s+){{0,5}}?"
    r"sponsorship"
    rf"|\b{_CANNOT}\s+(?:currently\s+)?(?:to\s+)?sponsor\b"
    r"|\bsponsorship\s+(?:for\s+this\s+(?:role|post|position|vacancy)\s+)?(?:is\s+)?(?:unfortunately\s+)?"
    r"not\s+(?:available|offered|provided|possible)"
    r"|\bnot\s+(?:meet|suitable|eligible)\b[^.]{0,120}\bsponsorship",
    re.I,
)
# ...unless only some people or some roles are refused.
_PARTLY = re.compile(
    r"\s*(?:for\s+(?:all|every)\b|(?:to|for)\s+(?:applicants|candidates|anyone|those)\s+(?:who|that)\b"
    r"|where\b|if\b|unless\b)",
    re.I,
)
_RELOCATION = re.compile(
    r"relocation\s+(?:package|support|assistance|bonus|allowance|budget|help)"
    r"|(?:help|support|assist)\w*\s+(?:you\s+)?(?:with\s+)?(?:your\s+)?relocat"
    r"|relocation\s+(?:is\s+)?(?:offered|provided|available|covered)",
    re.I,
)
_NEGATION = re.compile(
    r"\b(?:no|not|unable|cannot|can't|won't|will\s+not|do\s+not|don't|does\s+not|without"
    r"|isn't|is\s+not|are\s+not|aren't|never|nor)\b",
    re.I,
)
_WINDOW = 60


def visa_sponsorship(text: str | None) -> Statement:
    """A plain refusal outweighs any offer: adverts carry the standard welcome
    line even when their own text says this post is not sponsored."""
    if not text:
        return Statement.NOT_STATED
    if any(not _PARTLY.match(text, refusal.end()) for refusal in _REFUSAL.finditer(text)):
        return Statement.NOT_OFFERED
    found = _statement(text, _VISA)
    if found is Statement.NOT_STATED and _NHS_OFFER.search(text):
        return Statement.OFFERED
    return found


def relocation_support(text: str | None) -> Statement:
    return _statement(text, _RELOCATION)


def _statement(text: str | None, pattern: re.Pattern[str]) -> Statement:
    """Any negated mention wins: "we offer relocation but not visa
    sponsorship" must not read as a visa offer."""
    if not text:
        return Statement.NOT_STATED
    found = Statement.NOT_STATED
    for match in pattern.finditer(text):
        sentence_start = max(text.rfind(".", 0, match.start()) + 1, match.start() - _WINDOW)
        before = text[sentence_start : match.start()]
        after = text[match.end() : match.end() + 25]
        if _NEGATION.search(before) or re.match(r"\s*(?:is\s+)?not\b", after, re.I):
            return Statement.NOT_OFFERED
        found = Statement.OFFERED
    return found


_HEADER_VISA = re.compile(r"\bvisas?\b", re.I)
_HEADER_NEGATION = re.compile(r"\b(no|not|without|unable|cannot|can't|n/a)\b", re.I)


def header_visa(header: str | None) -> Statement:
    """An HN "Who is hiring" header ("Acme | Engineer | London | VISA |
    $150k"): a field naming visas is an offer unless it negates it ("No visa
    sponsorship")."""
    if not header:
        return Statement.NOT_STATED
    found = Statement.NOT_STATED
    for field in re.split(r"[|(),;]", header):
        if _HEADER_VISA.search(field):
            if _HEADER_NEGATION.search(field):
                return Statement.NOT_OFFERED
            found = Statement.OFFERED
    return found
