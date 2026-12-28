"""Stage 4: code drops people who asked to be removed, checks every person the
pages named, merges repeats, and keeps at most a few per organization. No
model."""

from __future__ import annotations

import copy
from collections import Counter
from urllib.parse import urlsplit

from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.search import FoundPerson
from app.pipelines.people_search.steps.gates import rules
from app.pipelines.people_search.steps.gates.removed import NamesCheck, without_removed

NONE_KEPT_NOTE = "No person passed the checks in this round."


class GatesStage:
    name = "gates"

    def __init__(self, policy: PeopleSearchPolicy, names_check: NamesCheck | None = None) -> None:
        self._policy = policy
        self._names_check = names_check

    async def run(self, state: SearchState) -> None:
        kept, removed = await self._checked(state, state.people)
        state.removed.update(removed)
        state.people = kept
        if not kept:
            state.notes.append(NONE_KEPT_NOTE)

    async def preview(self, state: SearchState) -> list[FoundPerson]:
        """Who the checks would keep right now, on copies, so the state the
        stages go on with is untouched."""
        kept, _ = await self._checked(state, copy.deepcopy(state.people))
        return kept

    async def _checked(
        self, state: SearchState, people: list[FoundPerson]
    ) -> tuple[list[FoundPerson], Counter[str]]:
        """Removal requests first, so a removed person never takes a place."""
        dropped = 0
        if self._names_check is not None:
            people, dropped = await without_removed(people, self._names_check)
        kept, removed = self._keep(state, people)
        if dropped:
            removed["removed"] += dropped
        return kept, removed

    def _keep(
        self, state: SearchState, people: list[FoundPerson]
    ) -> tuple[list[FoundPerson], Counter[str]]:
        brief = state.brief
        removed: Counter[str] = Counter()
        kinds = state.plan.kinds if state.plan else []
        skip_names = {rules.norm_name(n) for n in brief.skip_names}
        skip_domains = {d.lower() for d in brief.skip_domains}
        checked: dict[str, FoundPerson] = {}
        pages = {h.url: f"{h.title} {h.snippet} {urlsplit(h.url).path}" for h in state.hits}

        def _about(person: FoundPerson) -> str:
            return " ".join(f"{pages.get(s.url, '')} {s.quote}" for s in person.sources)

        for person in people:
            # A GitHub profile has no job title; the search found them by
            # language and place, so the title checks do not apply.
            github_only = person.found_by == ["github"]
            reason = (
                rules.real_name(person)
                or rules.name_in_quote(person)
                or (None if github_only else rules.has_title_or_org(person))
                or rules.current_role(person)
                or (None if github_only else rules.role_fit(person, state.roles, _about(person)))
                or rules.not_skipped(person, skip_names, skip_domains)
                or rules.wanted_kind(person, kinds)
                or rules.not_left_out(person, brief.leave_out)
            )
            if reason:
                removed[reason] += 1
                continue
            key = rules.dedup_key(person)
            if key not in checked:
                key = next((k for k, p in checked.items() if rules.same_person(p, person)), key)
            if key in checked:
                rules.merge(checked[key], person)
                removed["duplicate"] += 1
                continue
            checked[key] = person

        # Everyone wanted is from one employer: enough to choose from after some left.
        per_org_limit = (
            self._policy.max_employer_checks if brief.employer else self._policy.max_per_org
        )
        per_org: Counter[str] = Counter()
        kept: list[FoundPerson] = []
        for person in checked.values():
            org = (person.org_domain or person.org or "").lower().strip()
            if org and per_org[org] >= per_org_limit:
                removed["too_many_from_org"] += 1
                continue
            if len(kept) == self._policy.max_people_per_round:
                removed["over_limit"] += 1
                continue
            per_org[org] += 1
            kept.append(person)
        return kept, removed
