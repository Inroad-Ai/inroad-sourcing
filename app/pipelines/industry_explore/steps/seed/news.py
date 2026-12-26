"""Pure rules for an industry's news found by search: the searches, what kind
each result is, its date, and which company of the industry it is about.
No model: a result counts only when it names one of the industry's
companies."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import urlsplit

from app.domain.olostep import SearchHit
from app.pipelines.industry_explore.core.industry_list import Industry

_SKIP_HOSTS = (
    "wikipedia.org", "youtube.com", "facebook.com", "instagram.com", "x.com",
    "twitter.com", "tiktok.com", "pinterest.com", "reddit.com", "quora.com",
    "indeed.com", "glassdoor.com",
)  # fmt: skip
_FUNDING = (
    r"\b(raises?|raised|funding|series [a-e]|seed round|invest(s|ed|ment)"
    r"|backed|valuation|acquir(es|ed))\b"
)
_LAUNCH = (
    r"\b(launch(es|ed)?|unveil(s|ed)?|introduc(es|ed)|releas(es|ed)|debuts?"
    r"|new product|opens?)\b"
)
_HIRING = r"\b(hiring|hires|to hire|jobs|recruit(s|ing)?|headcount|expands? (its )?team)\b"
_KINDS = (
    ("funding", re.compile(_FUNDING, re.I)),
    ("launch", re.compile(_LAUNCH, re.I)),
    ("hiring", re.compile(_HIRING, re.I)),
)
_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
_MONTH_DAY_YEAR = re.compile(rf"\b({_MONTHS})[a-z]*\.?\s+(\d{{1,2}}),?\s+(20\d\d)\b", re.I)
_DAY_MONTH_YEAR = re.compile(rf"\b(\d{{1,2}})\s+({_MONTHS})[a-z]*\.?,?\s+(20\d\d)\b", re.I)
_ISO = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_AGO = re.compile(r"\b(\d{1,2})\s+(day|days|hour|hours|week|weeks)\s+ago\b", re.I)
_MONTH_NUM = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
)}  # fmt: skip
# Company names too common to find in a headline by themselves.
_COMMON_NAMES = {"group", "global", "international", "holdings", "company", "industries"}
MIN_NAME_CHARS = 4


@dataclass(frozen=True)
class NewsHit:
    kind: str
    url: str
    host: str
    title: str
    description: str | None
    happened_on: date
    dated: bool
    query: str


def news_queries(industry: Industry, today: date) -> list[tuple[str, str]]:
    """The month and year keep the results to recent news."""
    name, when = industry.name, today.strftime("%B %Y")
    return [
        ("funding", f"{name} company raises funding {when}"),
        ("launch", f"{name} company launches new product {when}"),
        ("hiring", f"{name} company hiring expansion {when}"),
    ]


_ACTION = re.compile(
    r"\s(raises?|raised|secures?|closes?|lands?|bags?|nabs?|gets?|launch(es|ed)?|unveils?"
    r"|introduces?|releases?|debuts?|opens?|hires?|is hiring|expands?|acquires?|announces?)\b",
    re.I,
)
_NAME_WORD = re.compile(r"^[A-Z0-9][\w&.'’-]*$")


def subject(title: str) -> str | None:
    """The company a headline is about: the capitalised words just before its
    action ("Furniture firm CasaOne raises..." gives CasaOne)."""
    head = _ACTION.search(title)
    if head is None:
        return None
    words = title[: head.start()].replace("’s", "").replace("'s", "").split()
    name: list[str] = []
    for word in reversed(words):
        if not _NAME_WORD.match(word) or len(name) == 4:
            break
        name.insert(0, word)
    found = " ".join(name).strip(" ,:;-")
    return found if len(found) >= 2 else None


def stated_date(text: str, today: date) -> date | None:
    """The first date the text states, if it is a real day not in the future."""
    found: date | None = None
    if m := _MONTH_DAY_YEAR.search(text):
        found = _day(int(m.group(3)), _MONTH_NUM[m.group(1)[:3].lower()], int(m.group(2)))
    elif m := _DAY_MONTH_YEAR.search(text):
        found = _day(int(m.group(3)), _MONTH_NUM[m.group(2)[:3].lower()], int(m.group(1)))
    elif m := _ISO.search(text):
        found = _day(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    elif m := _AGO.search(text):
        n, unit = int(m.group(1)), m.group(2).lower()
        found = today - (
            timedelta(weeks=n)
            if unit.startswith("week")
            else timedelta(days=n if unit.startswith("day") else 0)
        )
    if found is None or found > today:
        return None
    return found


def _day(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def kind_of(text: str, asked: str) -> str:
    for kind, words in _KINDS:
        if words.search(text):
            return kind
    return asked if asked in {"funding", "launch", "hiring"} else "other"


def hit_from(kind: str, query: str, hit: SearchHit, today: date) -> NewsHit | None:
    host = (urlsplit(hit.url).hostname or "").lower().removeprefix("www.")
    title = " ".join((hit.title or "").split())
    if not host or not title or any(host == h or host.endswith("." + h) for h in _SKIP_HOSTS):
        return None
    text = f"{title} {hit.description or ''}"
    when = stated_date(text, today)
    return NewsHit(
        kind=kind_of(title, kind),
        url=hit.url,
        host=host,
        title=title[:300],
        description=(hit.description or None) and hit.description[:500],
        happened_on=when or today,
        dated=when is not None,
        query=query,
    )


def _pattern(name: str) -> re.Pattern[str] | None:
    words = " ".join(name.split())
    if len(words) < MIN_NAME_CHARS or words.lower() in _COMMON_NAMES:
        return None
    return re.compile(rf"(?<![\w-]){re.escape(words)}(?![\w-])", re.IGNORECASE)


def company_of(
    title: str, description: str | None, host: str, companies: dict[str, str]
) -> str | None:
    """The domain of the industry company a result is about: its own site, or
    its name in the headline (then the snippet). None when it names none."""
    for domain in companies:
        if host == domain or host.endswith("." + domain):
            return domain
    for text in (title, description or ""):
        for domain, name in companies.items():
            pattern = _pattern(name)
            if pattern is not None and pattern.search(text):
                return domain
    return None
