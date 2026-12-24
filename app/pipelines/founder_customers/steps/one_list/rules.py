"""Rules for the one list of customers: which website belongs to a company found by
name only, and which companies take the places. Pure: no network.

A website is never guessed from the name. It is one that a published page
already gives: the page that named the company is on the company's own site,
or that page links to it. The name must also be the domain."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable

from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.shared.site_lists import NOT_COMPETITOR_DOMAINS
from app.pipelines.founder_customers.shared.text import domain_of, name_key
from app.pipelines.founder_customers.steps.companies.leads import COMPETITOR_CUSTOMERS, Candidate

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


def choose(
    candidates: Iterable[Candidate],
    *,
    limit: int,
    per_search: int,
    max_from_customer_pages: int,
) -> list[Candidate]:
    """Up to `limit` companies. The searches take turns: the best company of
    each search, then the second of each, and so on, at most `per_search` places
    each. A company two searches found uses one place. When every search has
    had its share, the best of the rest fill what is left. Companies known only
    from a competitor's customer page (famous names, mostly not a need) get
    `max_from_customer_pages` places in the turns and wait behind the others
    after that."""
    ordered = sorted(
        candidates,
        key=lambda c: (-c.score, c.domain is None, (c.name or c.key).casefold()),
    )
    only_pages = [c for c in ordered if c.sources == {COMPETITOR_CUSTOMERS}]
    waiting = {c.key for c in only_pages[max_from_customer_pages:]}
    by_search: dict[str, list[Candidate]] = {name: [] for name in searches.SEARCH_NAMES}
    for candidate in ordered:
        for name in {s for s in map(searches.search_of, candidate.sources) if s}:
            by_search[name].append(candidate)
    chosen: dict[str, Candidate] = {}
    used = dict.fromkeys(by_search, 0)
    progressed = True
    while progressed and len(chosen) < limit:
        progressed = False
        for name, found in by_search.items():
            if used[name] >= per_search or len(chosen) >= limit:
                continue
            for candidate in found:
                if candidate.key in chosen or candidate.key in waiting:
                    continue
                chosen[candidate.key] = candidate
                used[name] += 1
                progressed = True
                break
    for candidate in ordered:
        if len(chosen) >= limit:
            break
        chosen.setdefault(candidate.key, candidate)
    return sorted(
        chosen.values(),
        key=lambda c: (c.key in waiting, -c.score, c.domain is None, (c.name or c.key).casefold()),
    )
