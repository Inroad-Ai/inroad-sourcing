"""Small text helpers every step uses: names, website domains, quotes and
short terms. Pure."""

from __future__ import annotations

import re
from collections.abc import Iterable

from app.discovery.scope_policy import registrable_domain

MAX_NAME_CHARS = 80
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_LINK = re.compile(r"https?://|www\.", re.IGNORECASE)
_LEGAL = re.compile(
    r"\b(inc|incorporated|ltd|limited|llc|plc|gmbh|ag|sa|bv|corp|corporation|co|company)\b\.?"
)
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")


def name_key(name: str) -> str:
    """ "Acme Cloud, Inc." and "acme-cloud" give the same key."""
    return _NOT_ALNUM.sub("", _LEGAL.sub("", name.casefold()))


def domain_of(url_or_host: str | None) -> str | None:
    if not url_or_host:
        return None
    host = url_or_host.strip().lower()
    host = re.sub(r"^[a-z]+://", "", host).split("/", 1)[0].split(":", 1)[0]
    host = host.removeprefix("www.")
    return registrable_domain(host) if host else None


def quote_of(text: str, max_chars: int) -> str:
    """The text as found, whitespace collapsed, cut to `max_chars`."""
    return " ".join(text.split())[:max_chars]


def clean_terms(terms: Iterable[str], *, limit: int, max_chars: int) -> list[str]:
    """Trimmed, de-duplicated (case-insensitively), at most `limit`. Drops
    anything too long, and any email address or link the model wrote."""
    kept: list[str] = []
    seen: set[str] = set()
    for term in terms:
        text = " ".join(str(term).split())
        key = text.casefold()
        if not text or len(text) > max_chars or key in seen:
            continue
        if _EMAIL.search(text) or _LINK.search(text):
            continue
        seen.add(key)
        kept.append(text)
        if len(kept) == limit:
            break
    return kept


# Shorter names would match the start of unrelated ones.
MIN_PREFIX_CHARS = 5


def is_named(key: str, names: set[str]) -> bool:
    """A place often adds its branch to the name ("Starbucks Soho"), so a name
    also matches as the start of one."""
    return any(key == n or (len(n) >= MIN_PREFIX_CHARS and key.startswith(n)) for n in names)
