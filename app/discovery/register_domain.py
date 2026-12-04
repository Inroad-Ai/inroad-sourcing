"""Picks and checks a lead's domain among name-search candidates. Pure.
Nothing here builds a domain from a name: candidates come from a search."""

from __future__ import annotations

import re

_PARKED = (
    "domain is for sale",
    "this domain is for sale",
    "buy this domain",
    "domain may be for sale",
    "domain has expired",
    "this domain is parked",
    "parked free",
    "sedo domain parking",
    "register this domain",
)
# Legal suffixes carry no identity: "Acme Ltd" is named by "acme".
_SUFFIXES = frozenset(
    {"ltd", "limited", "llc", "inc", "corp", "corporation", "plc", "gmbh", "bv", "pte", "co"}
)
_MIN_PAGE_CHARS = 80
_COUNTRY_TLD = {"GB": "uk"}


def rank_domains(domains: list[str], country: str) -> list[str]:
    """.com first, then the lead's country TLD, then the shortest."""
    tld = _COUNTRY_TLD.get(country.upper(), country.lower())

    def key(domain: str) -> tuple[bool, bool, int]:
        return (
            not domain.endswith(".com"),
            not (domain.endswith(f".{tld}") or domain.endswith(f".co.{tld}")),
            len(domain),
        )

    return sorted(domains, key=key)


def is_parked(page_text: str) -> bool:
    lowered = page_text.lower()
    return len(page_text.strip()) < _MIN_PAGE_CHARS or any(m in lowered for m in _PARKED)


def page_names_company(name: str, page_text: str) -> bool:
    """Loose on purpose: the whole name, or its first distinctive word."""
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _SUFFIXES]
    if not words:
        return False
    page = re.sub(r"[^a-z0-9]", "", page_text.lower())
    joined = "".join(words)
    return joined in page or (len(words[0]) >= 4 and words[0] in page)
