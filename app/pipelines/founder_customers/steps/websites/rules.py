"""Which website belongs to a company found by name only. Pure.

A website is never guessed from the name. It is one that a published page
already gives: the page that named the company is on the company's own site,
or that page links to it. The name must also be the domain."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable

from app.pipelines.founder_customers.shared.site_lists import NOT_COMPETITOR_DOMAINS
from app.pipelines.founder_customers.shared.text import domain_of, name_key

MIN_NAME_CHARS = 3
# What companies add when the plain name was taken: getmoss.com, bendhq.com.
_BEFORE = ("get", "try", "use", "go", "join", "with")
_AFTER = ("app", "hq", "ai", "io", "labs", "tech", "inc", "group")


def _key(name: str) -> str:
    """ "Zūm Rails" is zumrails, as a domain would write it."""
    plain = unicodedata.normalize("NFKD", name)
    return name_key("".join(c for c in plain if not unicodedata.combining(c)))


def _matches(name: str, domains: Iterable[str]) -> str | None:
    """The one domain that is the name, else the one that is nearly it. Two
    that fit equally well prove nothing."""
    key = _key(name)
    if len(key) < MIN_NAME_CHARS:
        return None
    near = {f"{word}{key}" for word in _BEFORE} | {f"{key}{word}" for word in _AFTER}
    stems = {d: _key(d.split(".", 1)[0]) for d in domains if d not in NOT_COMPETITOR_DOMAINS}
    for wanted in ({key}, near):
        found = [domain for domain, stem in stems.items() if stem in wanted]
        if found:
            return found[0] if len(found) == 1 else None
    return None


def on_own_site(name: str, page_urls: Iterable[str]) -> str | None:
    """The domain of a page that named the company, when it is the company's."""
    return _matches(name, {d for d in map(domain_of, page_urls) if d})


def linked_from(name: str, links: Iterable[str]) -> str | None:
    """The domain such a page links to, when it is the company's."""
    return _matches(name, {d for d in map(domain_of, links) if d})
