"""Small text helpers shared by the feed/article parsers and the
classifier: HTML fragment to plain text, sentence splitting, bounded
excerpts. Plain text never leaves the process except as an excerpt."""

from __future__ import annotations

import re
import warnings

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

_WHITESPACE = re.compile(r"\s+")
# A sentence ends at . ! ? followed by space and a capital/quote/digit, or at
# a line break. Abbreviations ("Inc.") occasionally split early; the cost is
# only a shorter excerpt.
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[\"“'A-Z0-9])|\n+")


def collapse(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def html_to_text(fragment: str) -> str:
    """Text of an HTML fragment (feed summary, description). Never executes
    or follows anything - BeautifulSoup only parses."""
    if "<" not in fragment and "&" not in fragment:
        return collapse(fragment)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", MarkupResemblesLocatorWarning)
        soup = BeautifulSoup(fragment, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return collapse(soup.get_text(" "))


def truncate(text: str, limit: int) -> tuple[str, bool]:
    """(text cut to `limit` chars, whether it was cut)."""
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip(), True


def sentences(text: str) -> list[str]:
    return [collapse(part) for part in _SENTENCE_BREAK.split(text) if part and part.strip()]


def excerpt_around(sentence: str, start: int, end: int, limit: int) -> str:
    """The sentence, or a `limit`-char window of it centred on [start, end)."""
    if len(sentence) <= limit:
        return sentence
    middle = (start + end) // 2
    lo = max(0, min(middle - limit // 2, len(sentence) - limit))
    return sentence[lo : lo + limit].strip()
