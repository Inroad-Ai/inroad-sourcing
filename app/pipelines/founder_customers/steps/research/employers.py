"""Whether a job title names another employer: "CTO, Globex" on Acme's page is
somebody Acme quotes, not somebody Acme pays. The same rules as inroad-api's
`services/employers.py`, so both services agree. Pure."""

from __future__ import annotations

import re
from collections.abc import Iterable

_AT = re.compile(r"(?:\s@\s*|\s@|(?<=\S)\sat\s+)(?:the\s+)?(?P<employer>[A-Z0-9][^,;|()]*)")
# "CEO, previously at Globex" is a job here; "Former CTO at Globex" is not.
_PAST = re.compile(r"[\s,;|(-]*\b(?:previously|formerly|former|prev|ex)\b.*", re.IGNORECASE)
_TOP_JOB = re.compile(
    r"\b(?:ceo|cto|coo|cfo|cmo|cio|ciso|cpo|cro|founder|co-?founder|owner|proprietor|president"
    r"|managing director|chief(?:\s\w+){1,3}\sofficer)$",
    re.IGNORECASE,
)
_ORG_WORDS = frozenset(
    {
        "inc", "ltd", "limited", "llc", "plc", "gmbh", "corp", "corporation", "holdings",
        "capital", "ventures", "university", "college", "foundation", "institute", "bank",
        "technologies", "hospital", "studios",
    }
)  # fmt: skip
# After a comma these say more about the job here: a team, a rank or a region.
_JOB_WORDS = frozenset(
    {
        "ceo", "cto", "coo", "cfo", "cmo", "cio", "ciso", "cpo", "cro", "founder", "cofounder",
        "owner", "president", "chair", "chairman", "chairwoman", "chairperson", "board", "member",
        "director", "partner", "principal", "head", "lead", "manager", "chief", "officer", "vp",
        "interim", "acting", "global", "international", "worldwide", "group", "region", "regional",
        "north", "south", "east", "west", "central", "america", "americas", "europe", "emea",
        "apac", "asia", "africa", "pacific", "uk", "us", "usa", "eu", "mena", "latam", "canada",
        "india", "middle", "engineering", "product", "products", "technology", "sales",
        "marketing", "operations", "finance", "people", "design", "data", "security",
        "strategy", "growth", "research", "software", "platform", "cloud", "services", "phd",
        "md", "mba", "jr", "sr", "dr", "ms", "cpa",
    }
)  # fmt: skip
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
MIN_KEY = 3


def _words(text: str) -> list[str]:
    return _WORD.findall(text.casefold())


def _is_own(employer: str, own_names: Iterable[str]) -> bool:
    words = [word for word in _words(employer) if word not in _ORG_WORDS]
    key, initials = "".join(words), "".join(word[0] for word in words)
    for name in own_names:
        own = "".join(word for word in _words(name) if word not in _ORG_WORDS)
        if not own:
            continue
        short, long = sorted((key, own), key=len)
        if short == long or (len(short) >= MIN_KEY and short in long):
            return True
        if len(initials) >= MIN_KEY and initials == own:
            return True
    return False


def _after_comma(title: str) -> str | None:
    """What follows the comma, when it can only be an employer."""
    job, comma, rest = title.partition(",")
    words = _words(rest)
    if not comma or not words:
        return None
    named = len(words) > 1 and words[-1] in _ORG_WORDS
    after_top_job = bool(_TOP_JOB.search(job.strip())) and not _JOB_WORDS & set(words)
    return rest.strip() if named or after_top_job else None


def works_elsewhere(title: str, own_names: Iterable[str]) -> bool:
    """`own_names` are the company's name and its website's name, such as
    "Acme Cloud" and "acme". Unsure counts as working here."""
    own_names = list(own_names)
    now = _PAST.sub("", title).strip()
    if not now:
        return bool(title.strip())
    at = _AT.search(now)
    employer = at.group("employer") if at else _after_comma(now)
    return employer is not None and not _is_own(employer, own_names)
