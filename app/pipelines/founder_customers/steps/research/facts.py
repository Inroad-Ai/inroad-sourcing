"""The few lines of a customer's pages worth showing the model: the ones that
use the words this customer type was searched with, or that say how big the
business is. Choosing them in code is what lets every customer fit in one
model call. Pure."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from app.pipelines.founder_customers.steps.research.page_text import PageText
from app.pipelines.founder_customers.steps.research.rule_answers import dates_in

MIN_LINE_CHARS = 25
MAX_LINE_CHARS = 220
MAX_HEAD_CHARS = 200
_WORD = re.compile(r"[^\W\d_]{3,}", re.UNICODE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_STEM = 5
_COMMON = frozenset(
    {"about", "all", "and", "any", "are", "based", "business", "businesses", "can", "companies",
     "company", "for", "from", "good", "has", "have", "how", "into", "its", "job", "many", "more",
     "new", "not", "one", "open", "our", "out", "page", "posts", "several", "team", "that", "the",
     "their", "them", "they", "this", "use", "uses", "using", "was", "what", "when", "who", "will",
     "with", "work", "working", "works", "you", "your"}
)  # fmt: skip
# Says how big or how old a business is, whatever it sells.
_SIZE = re.compile(
    r"\b\d[\d,.]*\+?\s*(employees|people|locations|branches|campuses|students|stores|"
    r"customers|members|countries|offices)\b|\b(since|founded|established|family[- ]owned|"
    r"independent)\b",
    re.IGNORECASE,
)


_BOILERPLATE = re.compile(
    r"©|\breserved\b|\bcookies?\b|privacy policy|terms (of|and)|subscribe|log ?in\b|javascript",
    re.IGNORECASE,
)


def stems(phrases: Iterable[str]) -> set[str]:
    """ "migrate to containers" -> {"migra", "conta"}: an ending never hides
    a match."""
    return {
        word[:_STEM]
        for phrase in phrases
        for word in _WORD.findall(phrase.casefold())
        if word not in _COMMON
    }


def head(page: PageText) -> str:
    """What the page calls itself."""
    parts = [page.title, page.description]
    return " - ".join(p for p in parts if p)[:MAX_HEAD_CHARS]


def _lines(pages: Sequence[PageText]) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for page in pages:
        for raw in page.text.splitlines():
            for sentence in _SENTENCE.split(raw):
                line = " ".join(sentence.split())[:MAX_LINE_CHARS].strip()
                key = line.casefold()
                if len(line) < MIN_LINE_CHARS or key in seen or _BOILERPLATE.search(line):
                    continue
                seen.add(key)
                lines.append(line)
    return lines


def best_lines(
    pages: Sequence[PageText], wanted: set[str], *, max_chars: int, dates: bool = False
) -> list[str]:
    """Most matching lines first while they fit, then back in page order. With
    `dates`, a line that names a date counts too."""
    lines = _lines(pages)

    def score(line: str) -> int:
        found = {word[:_STEM] for word in _WORD.findall(line.casefold())}
        dated = 2 if dates and dates_in(line) else 0
        return 2 * len(found & wanted) + (2 if _SIZE.search(line) else 0) + dated

    order = sorted(range(len(lines)), key=lambda i: (-score(lines[i]), i))
    picked: list[int] = []
    used = 0
    for i in order:
        if used + len(lines[i]) > max_chars:
            continue
        picked.append(i)
        used += len(lines[i])
    return [lines[i] for i in sorted(picked)]
