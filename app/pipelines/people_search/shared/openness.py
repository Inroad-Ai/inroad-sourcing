"""Whether a page's own sentence says a person is happy to be contacted. Code
decides, from a small list of phrases, on the page's whole sentence. Unsure
means no answer: nobody is ever marked as closed."""

from __future__ import annotations

import re

_PHRASE = re.compile(
    r"\b(?:happy|glad|open|available|keen)\s+(?:to|for)\s+"
    r"(?:(?:have|having|grab|grabbing|do|doing)\s+)?(?:an?\s+)?(?:quick\s+|virtual\s+)?"
    r"(?:be(?:ing)?\s+contacted|coffee(?:\s+chats?)?|chats?|chatting|talk(?:ing)?|"
    r"connect(?:ing)?|mentor(?:ing|ship)?|advis(?:e|ing)|meet(?:ing)?|hear(?:ing)?\s+from|"
    r"conversations?|messages)\b"
    r"|\b(?:feel\s+free\s+to\s+reach\s+out|reach\s+out\s+to\s+me|coffee\s+chats?\s+welcome)\b",
    re.IGNORECASE,
)
# A sentence that denies it, dates it to the past or only asks.
_UNSURE = re.compile(
    r"\b(?:not|no|never|cannot|unable|stopped|was|were|used\s+to|previously|formerly|"
    r"unfortunately)\b|n['\u2019]t\b|\?\s*$",
    re.IGNORECASE,
)
_CONTACT_DETAIL = re.compile(r"@|\d[\d\s().-]{6,}\d")
_SENTENCES = re.compile(
    r"(?<!\b[A-Z]\.)(?<!\b[DM]r\.)(?<!\bMs\.)(?<!e\.g\.)(?<!i\.e\.)(?<=[.!?])\s+"
)


def sentences(line: str) -> list[str]:
    return [s for s in _SENTENCES.split(" ".join(line.split())) if s]


def phrase_start(sentence: str, max_chars: int) -> int | None:
    """Where the sentence says it, or None when it does not or cannot be kept."""
    # A sentence starting mid-way may have lost its "not".
    if len(sentence) > max_chars or sentence[:1].islower():
        return None
    if _UNSURE.search(sentence) or _CONTACT_DETAIL.search(sentence):
        return None
    match = _PHRASE.search(sentence)
    return match.start() if match else None
