"""People who asked to be removed. Asked of the suppression ledger the company
reads use, under every domain that ties a person to what we found. Anyone the
ledger does not clear is dropped, so a check that cannot be done shows nobody.
So is every other record of theirs in the same call (rules.same_person): a page
that leaves out the company must not bring them back. No name is logged here."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from app.pipelines.people_search.schemas.search import FoundPerson
from app.pipelines.people_search.steps.gates import rules
from app.pipelines.people_search.steps.search.rules import host_of

# (domain, name) pairs in, the pairs no suppression matches out.
NamesCheck = Callable[[list[tuple[str, str]]], Awaitable[set[tuple[str, str]]]]


def _domains(person: FoundPerson) -> list[str]:
    """Their organization's, the pages that named them, and their own site."""
    found = [person.org_domain or "", host_of(person.links.website or "")]
    found += [host_of(s.url) for s in person.sources]
    return [d for d in dict.fromkeys(found) if d]


async def without_removed(
    people: list[FoundPerson], check: NamesCheck
) -> tuple[list[FoundPerson], int]:
    """(who may be shown, how many may not)."""
    pairs = [(domain, p.name) for p in people for domain in _domains(p)]
    allowed = await check(pairs)
    cleared: list[FoundPerson] = []
    refused: list[FoundPerson] = []
    for person in people:
        domains = _domains(person)
        passed = domains and all((d, person.name) in allowed for d in domains)
        (cleared if passed else refused).append(person)
    # Against the refused only, never one dropped here: a record with no company
    # must not carry the refusal on to a namesake somewhere else.
    kept = [p for p in cleared if not any(rules.same_person(p, gone) for gone in refused)]
    return kept, len(people) - len(kept)
