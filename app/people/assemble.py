"""Turn one run's page extractions into a PeopleBatch (PR #8 Stage 3). Pure.
See docs/people/DESIGN.md section 7.

Identity is resolved across every page of the run with the Stage 1
resolver (rules 2, 3, 5, 9, 11). On top of that, one page-level rule:
**a page that contains an ambiguous name creates no contact association at
all.** Ambiguity means the page's structure may have been misread, so
every person channel read from that page is dropped before resolution -
for every name on it, not just the ambiguous one. The people themselves
are still observed from it when otherwise unambiguous.

The batch is built through the Stage 1 PeopleBatch contract, which
re-checks that every observation cites a page revision in the batch that
lists the person."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from app.domain.people import (
    MAX_EXCERPTS_PER_TARGET,
    ChannelKind,
    ObservedChannel,
    PageObservation,
    PeopleBatch,
    PeopleProvider,
)
from app.domain.people_identity import PersonCandidate, ResolutionCounters, resolve_people
from app.domain.people_keys import name_key
from app.people.extract import PageCompleteness, PageExtraction


@dataclass
class AssemblyCounters:
    people_candidates: int = 0
    people_accepted: int = 0
    ambiguous_identity: int = 0
    channels_accepted: int = 0
    channels_shared: int = 0
    channels_dropped_ambiguous_page: int = 0
    people_over_limit: int = 0


@dataclass(frozen=True)
class Assembly:
    batch: PeopleBatch
    counters: AssemblyCounters = field(default_factory=AssemblyCounters)
    # Final per-page completeness, after the ambiguity downgrade.
    page_states: dict[str, PageCompleteness] = field(default_factory=dict)

    @property
    def limit_hit(self) -> bool:
        return self.counters.people_over_limit > 0


def assemble_batch(
    domain: str,
    pages: Sequence[PageExtraction],
    *,
    observed_at: datetime,
    max_people: int,
) -> Assembly:
    counters = AssemblyCounters()
    pages = _unique_pages(pages)
    candidates = [candidate for page in pages for candidate in page.candidates]
    counters.people_candidates = len(candidates)

    first = resolve_people(candidates, domain=domain)
    ambiguous = {rejected.name_key for rejected in first.rejected}
    tainted = {c.page_url for c in candidates if name_key(c.display_name) in ambiguous}
    if tainted:
        stripped: list[PersonCandidate] = []
        for candidate in candidates:
            if candidate.page_url in tainted and candidate.channels:
                counters.channels_dropped_ambiguous_page += len(candidate.channels)
                candidate = replace(candidate, channels=())
            stripped.append(candidate)
        candidates = stripped
    resolution = resolve_people(candidates, domain=domain)

    people = list(resolution.people)
    if len(people) > max_people:
        counters.people_over_limit = len(people) - max_people
        people = people[:max_people]  # resolver output is ordered by name key
    _count(counters, resolution.counters, people)

    # A page holding an ambiguous name is not a trustworthy listing either:
    # it can never count anyone as absent.
    states = {
        page.page_url: PageCompleteness.AMBIGUOUS if page.page_url in tainted else page.state
        for page in pages
    }
    person_slots = {(c.kind, c.value_key) for person in people for c in person.channels}
    company = _company_channels(pages, exclude=person_slots)
    batch = PeopleBatch(
        domain=domain,
        provider=PeopleProvider.FIRST_PARTY,
        observed_at=observed_at,
        pages=tuple(
            PageObservation(
                normalized_url=page.page_url,
                revision_hash=page.revision_hash,
                complete=states[page.page_url] is PageCompleteness.CONFIDENT,
                # No attestation here: assembly is pure and cannot know a
                # page was fetched. The provider attests (D21).
                extractor_version=page.extractor_version,
                listed_name_keys=page.listed_name_keys,
            )
            for page in pages
        ),
        people=tuple(people),
        company_channels=tuple(company),
    )
    return Assembly(batch=batch, counters=counters, page_states=states)


def _unique_pages(pages: Sequence[PageExtraction]) -> list[PageExtraction]:
    """One extraction per URL (the provider dedupes final URLs; this is the
    contract's guarantee), ordered by URL."""
    seen: dict[str, PageExtraction] = {}
    for page in pages:
        seen.setdefault(page.page_url, page)
    return [seen[url] for url in sorted(seen)]


def _count(counters: AssemblyCounters, resolved: ResolutionCounters, people: list) -> None:
    counters.people_accepted = len(people)
    counters.ambiguous_identity = resolved.names_rejected
    counters.channels_shared = resolved.channels_shared
    counters.channels_accepted = sum(len(person.channels) for person in people)


def _company_channels(
    pages: Sequence[PageExtraction], *, exclude: set[tuple[ChannelKind, str]]
) -> list[ObservedChannel]:
    """Company inboxes across pages, one per value, evidence merged (at most
    two excerpts per revision), never a value a person holds."""
    merged: dict[tuple[ChannelKind, str], ObservedChannel] = {}
    for page in pages:
        for channel in page.company_channels:
            slot = (channel.kind, channel.value_key)
            if slot in exclude:
                continue
            if slot not in merged:
                merged[slot] = channel
                continue
            known = merged[slot]
            evidence = list(known.evidence)
            for ref in channel.evidence:
                same_revision = [
                    e
                    for e in evidence
                    if (e.page_url, e.revision_hash) == (ref.page_url, ref.revision_hash)
                ]
                if ref not in evidence and len(same_revision) < MAX_EXCERPTS_PER_TARGET:
                    evidence.append(ref)
            merged[slot] = replace(known, evidence=tuple(evidence))
    return [merged[slot] for slot in sorted(merged, key=lambda item: (item[0].value, item[1]))]
