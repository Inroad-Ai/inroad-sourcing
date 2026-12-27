"""What code checks in a plan, the plan built without the model, and what a
round searches. The model is asked for limits; code enforces them."""

from __future__ import annotations

import re

from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.schemas.plan import PERSON_KINDS, SearchPlan
from app.pipelines.people_search.schemas.search import PeopleSearchBrief

_UNSAFE = re.compile(r"@|https?://|www\.", re.IGNORECASE)
STOP_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "at",
        "for",
        "from",
        "in",
        "into",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
        "who",
        "people",
        "person",
        "persons",
        "someone",
        "anyone",
        "working",
        "work",
        "works",
        "based",
    ]
)


# Words that mean the people wanted write software. The model is asked for the
# kind, but a model that answers "other" must not switch GitHub off.
_DEVELOPER_WORDS = re.compile(
    r"\b(developers?|engineers?|programmers?|maintainers?|contributors?|open[- ]source|"
    r"software|devops|sre|coders?|hackers?)\b",
    re.IGNORECASE,
)


def _developer_wanted(plan: SearchPlan, brief: PeopleSearchBrief) -> bool:
    text = " ".join([brief.who, *plan.roles, *plan.role_synonyms])
    return bool(_DEVELOPER_WORDS.search(text))


def _clean(items: list[str], limit: int, max_chars: int) -> list[str]:
    seen: set[str] = set()
    kept: list[str] = []
    for item in items:
        text = " ".join(item.split())[:max_chars].strip()
        if not text or _UNSAFE.search(text) or text.lower() in seen:
            continue
        seen.add(text.lower())
        kept.append(text)
        if len(kept) == limit:
            break
    return kept


def check_plan(
    plan: SearchPlan, brief: PeopleSearchBrief, policy: PeopleSearchPolicy
) -> SearchPlan:
    cap = policy.max_term_chars
    kinds = [k for k in dict.fromkeys(k.strip().lower() for k in plan.kinds) if k in PERSON_KINDS]
    if "developer" not in kinds and _developer_wanted(plan, brief):
        kinds.append("developer")
    checked = SearchPlan(
        kinds=kinds,
        roles=_clean(plan.roles, policy.max_roles, cap),
        role_synonyms=_clean(plan.role_synonyms, policy.max_role_synonyms, cap),
        topics=_clean(plan.topics, policy.max_topics, cap),
        places=_clean(plan.places or brief.where, policy.max_places, cap),
        queries=_clean(plan.queries, policy.max_queries, cap),
        too_vague=plan.too_vague,
        widen_prompts=_clean(plan.widen_prompts, policy.max_widen_prompts, cap),
    )
    if not checked.too_vague and not checked.queries:
        checked.queries = fallback_plan(brief, policy).queries
    return checked


def _own_words(brief: PeopleSearchBrief) -> list[str]:
    return [w for w in re.findall(r"[^\W\d_][\w'-]*", brief.who) if w.lower() not in STOP_WORDS]


# Fewer words than this may be too vague to search: the plan decides first.
MIN_EARLY_WORDS = 2


def early_queries(brief: PeopleSearchBrief, policy: PeopleSearchPolicy) -> list[str]:
    """Searches in the user's own words, sent while the plan is being made. None
    for a request that brings its plan, or that says too little to search."""
    if brief.plan is not None or len(_own_words(brief)) < MIN_EARLY_WORDS:
        return []
    place = f" {brief.where[0]}" if brief.where else ""
    # The place is kept whole: cut from the end, a long "who" would lose it.
    room = max(0, policy.max_term_chars - len(" speakers") - len(place))
    who = " ".join(brief.who.split())[:room].strip()
    if not who:
        return []
    queries = [f"{who}{place}", f"{who} speakers{place}"]
    return _clean(queries, policy.max_early_searches, policy.max_term_chars)


def fallback_plan(brief: PeopleSearchBrief, policy: PeopleSearchPolicy) -> SearchPlan:
    """From the user's own words, when the model is unavailable."""
    words = _own_words(brief)
    place = brief.where[0] if brief.where else ""
    queries = [f"{brief.who} {place}".strip(), f"{brief.who} team", f"{brief.who} speakers"]
    return SearchPlan(
        roles=_clean(words, policy.max_roles, policy.max_term_chars),
        places=_clean(brief.where, policy.max_places, policy.max_term_chars),
        queries=_clean(queries, policy.max_queries, policy.max_term_chars),
    )


def round_place(plan: SearchPlan, round_: int) -> str | None:
    """Round 0 the narrowest place, rounds 1 and 2 the next one. One place
    only: the wider rounds search anywhere."""
    if round_ == 0:
        return plan.places[0] if plan.places else None
    return plan.places[1] if len(plan.places) > 1 else None


def round_roles(plan: SearchPlan, round_: int) -> list[str]:
    """The titles a person may hold: the roles and their synonyms in every
    round. Round 2 also searches by the synonyms (round_queries)."""
    return plan.roles + plan.role_synonyms


def _widest_round(plan: SearchPlan, limit: int) -> list[str]:
    """The synonyms, each with the subject, so a title search never forgets it,
    and one of the plan's own searches about the subject within the limit."""
    topic = plan.topics[0] if plan.topics else ""
    synonyms = [
        synonym if not topic or topic.lower() in synonym.lower() else f"{synonym} {topic}"
        for synonym in plan.role_synonyms
    ]
    if not plan.queries:
        return synonyms
    own = next(
        (q for q in plan.queries if any(t.lower() in q.lower() for t in plan.topics)),
        plan.queries[0],
    )
    rest = [q for q in plan.queries if q != own]
    return synonyms[: limit - 1] + [own] + synonyms[limit - 1 :] + rest


def round_queries(
    plan: SearchPlan, round_: int, place: str | None, policy: PeopleSearchPolicy
) -> list[str]:
    limit = policy.searches_for(round_)
    base = _widest_round(plan, limit) if round_ >= 2 else list(plan.queries)
    queries: list[str] = []
    for query in base:
        text = query
        for known in plan.places:
            text = re.sub(rf"\b{re.escape(known)}\b", " ", text, flags=re.IGNORECASE)
        text = " ".join(text.split())
        if place:
            text = f"{text} {place}"
        if text and text.lower() not in (q.lower() for q in queries):
            queries.append(text)
    return queries[:limit]
