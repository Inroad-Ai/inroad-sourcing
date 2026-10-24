"""Conservative identity resolution for people observations (PR #8). Pure.
See docs/people/DESIGN.md section 7.

False negatives over wrong merges. A person is (domain, name_key) - never
matched across domains, never by email or profile URL, never fuzzily.
Whenever the evidence could be two different people, the whole name is
rejected for the run (rule 11): affiliations, roles and channels alike.
An ambiguous identity never acquires a contact channel, and a rejected
name leaves behind only (name_key, reason) - no names, titles or values.

Two steps:
- resolve_people: within one run's candidates (rules 2, 3, 5, 9, 11).
- check_against_existing: against what is already stored (rule 4), so a
  conflicting new observation is quarantined - not written, not merged -
  until the stored one ages out of currency."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from app.domain.people import (
    MAX_CHANNELS_PER_PERSON,
    MAX_EXCERPTS_PER_TARGET,
    AffiliationKind,
    ChannelKind,
    ChannelOrigin,
    ChannelSubject,
    EvidenceRef,
    ObservedAffiliation,
    ObservedChannel,
    ObservedPerson,
    ObservedRole,
    RoleFunction,
)
from app.domain.people_keys import name_key, title_key
from app.domain.people_titles import label_title


class IdentityRejection(StrEnum):
    # Same name, same affiliation kind, two different titles on one page.
    SAME_PAGE_TITLE_CONFLICT = "same_page_title_conflict"
    # Same name, same kind, titles with different known functions on two
    # pages of one run.
    CROSS_PAGE_FUNCTION_CONFLICT = "cross_page_function_conflict"
    # A new known function while a stored role of another known function
    # is still current.
    CONFLICTS_WITH_EXISTING = "conflicts_with_existing"
    # A channel of this name is stored for a different person.
    CHANNEL_OWNED_BY_OTHER = "channel_owned_by_other"


@dataclass(frozen=True)
class ChannelCandidate:
    """An accepted person channel from inside one person's card or JSON-LD
    object (acceptance already classified it)."""

    kind: ChannelKind
    value: str
    value_key: str
    origin: ChannelOrigin
    evidence: EvidenceRef


@dataclass(frozen=True)
class PersonCandidate:
    """One accepted name (and optional accepted title) from one card or
    JSON-LD object on one page."""

    display_name: str
    kind: AffiliationKind
    title: str | None
    evidence: EvidenceRef
    channels: tuple[ChannelCandidate, ...] = ()

    @property
    def page_url(self) -> str:
        return self.evidence.page_url


@dataclass(frozen=True)
class RejectedName:
    """All that survives a rejection: no name, title or channel value."""

    name_key: str
    reason: IdentityRejection


@dataclass
class ResolutionCounters:
    candidates: int = 0
    people_accepted: int = 0
    names_rejected: int = 0
    channels_shared: int = 0
    channels_over_limit: int = 0


@dataclass(frozen=True)
class Resolution:
    people: tuple[ObservedPerson, ...]
    rejected: tuple[RejectedName, ...]
    counters: ResolutionCounters = field(default_factory=ResolutionCounters)


def _known(function: RoleFunction) -> bool:
    return function is not RoleFunction.UNKNOWN


def _cap_evidence(refs: Iterable[EvidenceRef]) -> tuple[EvidenceRef, ...]:
    """At most MAX_EXCERPTS_PER_TARGET per revision, deterministic order."""
    kept: list[EvidenceRef] = []
    seen: dict[tuple[str, str], int] = defaultdict(int)
    unique = {(ref.page_url, ref.revision_hash, ref.excerpt): ref for ref in refs}
    for key in sorted(unique):
        ref = unique[key]
        slot = (ref.page_url, ref.revision_hash)
        if seen[slot] < MAX_EXCERPTS_PER_TARGET:
            seen[slot] += 1
            kept.append(ref)
    return tuple(kept)


def _display_name(candidates: Sequence[PersonCandidate]) -> str:
    # Variants of one key differ only in case/diacritics. Prefer a form that
    # is not all caps, then the lexicographically smallest - deterministic.
    names = sorted({candidate.display_name for candidate in candidates})
    mixed = [name for name in names if not name.isupper()]
    return (mixed or names)[0]


def resolve_people(candidates: Sequence[PersonCandidate], *, domain: str) -> Resolution:
    counters = ResolutionCounters(candidates=len(candidates))
    by_key: dict[str, list[PersonCandidate]] = defaultdict(list)
    for candidate in candidates:
        by_key[name_key(candidate.display_name)].append(candidate)

    rejected: dict[str, IdentityRejection] = {}

    for key, group in by_key.items():
        # Rule 2: within one page and one kind, two different titles for one
        # name are two people we cannot tell apart.
        titles_on_page: dict[tuple[str, AffiliationKind], set[str]] = defaultdict(set)
        for candidate in group:
            if candidate.title:
                titles_on_page[(candidate.page_url, candidate.kind)].add(title_key(candidate.title))
        if any(len(keys) > 1 for keys in titles_on_page.values()):
            rejected[key] = IdentityRejection.SAME_PAGE_TITLE_CONFLICT
            continue
        # Rule 3: across pages of this run, per kind, known functions must
        # agree. Unknown (no lexicon term) never conflicts.
        functions: dict[AffiliationKind, set[RoleFunction]] = defaultdict(set)
        for candidate in group:
            if candidate.title:
                function = label_title(candidate.title).function
                if _known(function):
                    functions[candidate.kind].add(function)
        if any(len(found) > 1 for found in functions.values()):
            rejected[key] = IdentityRejection.CROSS_PAGE_FUNCTION_CONFLICT

    # Rule 9: a channel value seen under two different names anywhere in the
    # run belongs to neither. Rejected names still count as owners here: an
    # address shared with an ambiguous card is not safely anyone's.
    channel_owners: dict[tuple[ChannelKind, str], set[str]] = defaultdict(set)
    for key, group in by_key.items():
        for candidate in group:
            for channel in candidate.channels:
                channel_owners[(channel.kind, channel.value_key)].add(key)
    shared = {slot for slot, owners in channel_owners.items() if len(owners) > 1}

    people: list[ObservedPerson] = []
    for key in sorted(by_key):
        if key in rejected:
            continue
        group = by_key[key]
        people.append(_build_person(key, group, domain=domain, shared=shared, counters=counters))

    counters.people_accepted = len(people)
    counters.names_rejected = len(rejected)
    counters.channels_shared = len(shared)
    return Resolution(
        people=tuple(people),
        rejected=tuple(RejectedName(key, rejected[key]) for key in sorted(rejected)),
        counters=counters,
    )


def _build_person(
    key: str,
    group: Sequence[PersonCandidate],
    *,
    domain: str,
    shared: set[tuple[ChannelKind, str]],
    counters: ResolutionCounters,
) -> ObservedPerson:
    affiliations: list[ObservedAffiliation] = []
    by_kind: dict[AffiliationKind, list[PersonCandidate]] = defaultdict(list)
    for candidate in group:
        by_kind[candidate.kind].append(candidate)
    for kind in sorted(by_kind, key=lambda value: value.value):
        members = by_kind[kind]
        roles_by_key: dict[str, list[PersonCandidate]] = defaultdict(list)
        for candidate in members:
            if candidate.title:
                roles_by_key[title_key(candidate.title)].append(candidate)
        roles = []
        for role_key in sorted(roles_by_key):
            holders = roles_by_key[role_key]
            title = sorted({holder.title for holder in holders if holder.title})[0]
            labels = label_title(title)
            roles.append(
                ObservedRole(
                    title=title,
                    title_key=role_key,
                    function=labels.function,
                    seniority=labels.seniority,
                    lexicon_version=labels.lexicon_version,
                    evidence=_cap_evidence(holder.evidence for holder in holders),
                )
            )
        affiliations.append(
            ObservedAffiliation(
                kind=kind,
                roles=tuple(roles),
                evidence=_cap_evidence(member.evidence for member in members),
            )
        )

    by_channel: dict[tuple[ChannelKind, str], list[ChannelCandidate]] = defaultdict(list)
    for candidate in group:
        for channel in candidate.channels:
            slot = (channel.kind, channel.value_key)
            if slot not in shared:
                by_channel[slot].append(channel)
    channels: tuple[ObservedChannel, ...] = ()
    if len(by_channel) > MAX_CHANNELS_PER_PERSON:
        # More addresses than one person plausibly publishes: the card was
        # probably misread. Attach none rather than guess which are theirs.
        counters.channels_over_limit += 1
    else:
        channels = tuple(
            ObservedChannel(
                subject=ChannelSubject.PERSON,
                kind=slot[0],
                value=sorted(found.value for found in by_channel[slot])[0],
                value_key=slot[1],
                origin=min((found.origin for found in by_channel[slot]), key=lambda o: o.value),
                evidence=_cap_evidence(found.evidence for found in by_channel[slot]),
            )
            for slot in sorted(by_channel, key=lambda value: (value[0].value, value[1]))
        )

    return ObservedPerson(
        domain=domain,
        name_key=key,
        display_name=_display_name(group),
        affiliations=tuple(affiliations),
        channels=channels,
    )


# --- against stored state (rule 4) --------------------------------------------


@dataclass(frozen=True)
class ExistingRole:
    kind: AffiliationKind
    function: RoleFunction
    last_observed_at: datetime


@dataclass(frozen=True)
class ExistingState:
    """What persistence (Stage 2) knows about a domain, reduced to what the
    conflict rules need. Keys are name keys; no names or values."""

    roles: Mapping[str, Sequence[ExistingRole]] = field(default_factory=dict)
    # (kind, value_key) -> name_key of the person a stored channel belongs to.
    channel_owners: Mapping[tuple[ChannelKind, str], str] = field(default_factory=dict)
    # People whose listing is derived as no_longer_listed: their old roles
    # no longer block a role change.
    no_longer_listed: frozenset[str] = frozenset()


def check_against_existing(
    resolution: Resolution,
    existing: ExistingState,
    *,
    now: datetime,
    current_window: timedelta,
) -> Resolution:
    """Quarantine (reject for this run) every resolved person whose new
    observation conflicts with stored, still-current state. Accepting a real
    role change late is the price of never merging two people early."""
    accepted: list[ObservedPerson] = []
    rejected = list(resolution.rejected)
    for person in resolution.people:
        reason = _conflict(person, existing, now=now, current_window=current_window)
        if reason is None:
            accepted.append(person)
        else:
            rejected.append(RejectedName(person.name_key, reason))
    counters = ResolutionCounters(
        candidates=resolution.counters.candidates,
        people_accepted=len(accepted),
        names_rejected=len(rejected),
        channels_shared=resolution.counters.channels_shared,
        channels_over_limit=resolution.counters.channels_over_limit,
    )
    return Resolution(
        people=tuple(accepted),
        rejected=tuple(sorted(rejected, key=lambda item: (item.name_key, item.reason.value))),
        counters=counters,
    )


def _conflict(
    person: ObservedPerson,
    existing: ExistingState,
    *,
    now: datetime,
    current_window: timedelta,
) -> IdentityRejection | None:
    for channel in person.channels:
        owner = existing.channel_owners.get((channel.kind, channel.value_key))
        if owner is not None and owner != person.name_key:
            return IdentityRejection.CHANNEL_OWNED_BY_OTHER
    if person.name_key in existing.no_longer_listed:
        return None
    stored = existing.roles.get(person.name_key, ())
    for affiliation in person.affiliations:
        current_known = {
            role.function
            for role in stored
            if role.kind is affiliation.kind
            and _known(role.function)
            and now - role.last_observed_at <= current_window
        }
        new_known = {role.function for role in affiliation.roles if _known(role.function)}
        if current_known and new_known and not new_known <= current_known:
            return IdentityRejection.CONFLICTS_WITH_EXISTING
    return None
