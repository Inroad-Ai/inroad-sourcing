"""Which job titles to show the model, from the buyer titles the founder gave.
The same words and idea as inroad-api's `services/buyer_match.py`, so both
services agree on who the buyer is. Pure."""

from __future__ import annotations

import re
from collections.abc import Sequence

# How well a title fits, best first.
BUYER, SAME_TEAM, LEADER = 3, 2, 1

_WORD = re.compile(r"[a-z0-9]+")
_FILLER = frozenset({"of", "the", "and", "for", "a", "an", "at", "in", "or", "co"})
_FULL = {
    "cto": "chief technology officer",
    "ceo": "chief executive officer",
    "coo": "chief operating officer",
    "cmo": "chief marketing officer",
    "cio": "chief information officer",
    "ciso": "chief information security officer",
    "cpo": "chief product officer",
    "sre": "site reliability engineering",
    "cofounder": "founder",
    "engineer": "engineering",
    "engineers": "engineering",
    "operations": "operating",
}
# These say how senior someone is, not what they look after.
_RANK = frozenset(
    {
        "executive", "chief", "officer", "vp", "president", "head", "director", "manager",
        "lead", "senior", "general", "managing", "founder",
    }
)  # fmt: skip
# One team under many names: whoever runs it buys for it.
_TECH = frozenset(
    {
        "engineering", "technology", "technical", "platform", "infrastructure", "devops",
        "reliability", "software", "cloud", "developer", "it",
    }
)  # fmt: skip
_SENIOR = frozenset({"founder", "c_level", "vp", "head_or_director", "manager"})
_TOPS = (
    {"founder"},
    {"owner"},
    {"proprietor"},
    {"president"},
    {"managing", "director"},
    {"chief", "executive", "officer"},
)
# "CEO if under 30 people": the condition is not part of the title.
_CONDITION = re.compile(r"\s*(\(|\b(if|when|where|for companies)\b).*", re.IGNORECASE)
# After the best fits, the rest go by how senior they are.
_LEVEL = {"founder": 0, "c_level": 1, "vp": 2, "head_or_director": 3, "manager": 4}


def _words(title: str) -> set[str]:
    text = title.casefold().replace("vice president", "vp")
    full = " ".join(_FULL.get(word, word) for word in _WORD.findall(text))
    return set(full.split()) - _FILLER


def _topics(words: set[str]) -> set[str]:
    return {"tech" if word in _TECH else word for word in words - _RANK}


def _job(title: str) -> set[str]:
    """The words about the job. After a comma is often the employer, so that
    part counts only when the first one names no team ("VP, Engineering")."""
    first = _words(title.split(",", 1)[0])
    return first if _topics(first) or any(top <= first for top in _TOPS) else _words(title)


def fit_of(title: str, seniority: str | None, buyer_titles: Sequence[str]) -> tuple[int, int]:
    """(fit, position of the buyer title that fits). Fit 0 is nobody to write
    to: the wanted title itself is best, then a senior person of the same
    team, then the leader of the company."""
    words = _job(title)
    wanted_words = [_words(_CONDITION.sub("", wanted)) for wanted in buyer_titles]
    for position, need in enumerate(wanted_words):
        if need and need <= words:
            return BUYER, position
    if seniority in _SENIOR:
        for position, need in enumerate(wanted_words):
            if _topics(need) & _topics(words):
                return SAME_TEAM, position
    return (LEADER, 0) if any(top <= words for top in _TOPS) else (0, 0)


def level_of(seniority: str | None) -> int:
    return _LEVEL.get(seniority or "", len(_LEVEL))


def looks_like_a_title(text: str) -> bool:
    """A job title is a short phrase. A sentence from a page ("Our success is
    measured by:") is not."""
    text = text.strip()
    return bool(text) and not text.endswith(":") and len(text.split()) <= 8
