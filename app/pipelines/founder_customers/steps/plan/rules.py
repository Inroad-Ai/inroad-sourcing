"""Turns the model's plan into one the later stages can trust, and builds a
plan from the founder's own words when the model is unavailable. Pure: no
network, no model, no database."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.customer_search import (
    BriefCustomerType,
    CustomerSearchBrief,
)
from app.pipelines.founder_customers.schemas.plan import SearchChoice, SearchPlan, TypePlan
from app.pipelines.founder_customers.shared.job_titles import (
    is_general_role,
    is_general_technology,
)
from app.pipelines.founder_customers.shared.text import clean_terms
from app.pipelines.founder_customers.steps.plan.place_categories import (
    COMPANY_CATEGORIES,
    PLACE_CATEGORIES,
    categories_named,
)

# Company discovery already searches job boards for the plan's roles, so a
# web search about hiring would pay for the same companies twice.
_HIRING = re.compile(
    r"\b(hir(?:e|es|ing)|recruit(?:s|ing|ment)?|jobs?|vacanc(?:y|ies)|careers?)\b", re.IGNORECASE
)

NO_PLACE_CATEGORY_NOTE = 'The local places map has no category for "{name}".'


def _where_words(brief: CustomerSearchBrief) -> str:
    if brief.where.cities:
        return brief.where.cities[0]
    if brief.where.countries:
        return brief.where.countries[0]
    return ""


def _fallback_type(
    customer_type: BriefCustomerType, brief: CustomerSearchBrief, policy: CustomerSearchPolicy
) -> TypePlan:
    if customer_type.kind == "company":
        # Without the model: the founder's signals as phrases, the tools the
        # product works with as technologies, the type's name as a search.
        # Job titles and company kinds can't be guessed, so they stay empty.
        where = _where_words(brief)
        return _company_plan(
            customer_type.id,
            TypePlan(
                id=customer_type.id,
                need_phrases=customer_type.signals,
                tech_terms=brief.product.works_with,
                web_queries=[f"{customer_type.name} {where}".strip()],
            ),
            policy,
        )
    if customer_type.kind == "place":
        # Only the plain words are known without the model ("Dental clinics").
        return TypePlan(
            id=customer_type.id,
            place_categories=categories_named(customer_type.name)[: policy.max_place_categories],
        )
    where = _where_words(brief)
    queries = [f"{customer_type.name} {where}".strip(), *customer_type.signals]
    return TypePlan(
        id=customer_type.id,
        web_queries=clean_terms(
            queries, limit=policy.max_web_queries, max_chars=policy.max_term_chars
        ),
    )


def _fallback_competitor_queries(
    brief: CustomerSearchBrief, policy: CustomerSearchPolicy
) -> list[str]:
    category = brief.product.category
    return clean_terms(
        [category, f"{category} alternatives", brief.product.one_liner],
        limit=policy.max_competitor_queries,
        max_chars=policy.max_term_chars,
    )


def fallback_plan(brief: CustomerSearchBrief, policy: CustomerSearchPolicy) -> SearchPlan:
    types = [_fallback_type(t, brief, policy) for t in brief.customer_types]
    choices, types = plan_searches([], types, brief, policy)
    return SearchPlan(
        competitor_queries=_fallback_competitor_queries(brief, policy),
        customer_types=types,
        searches=choices,
        source="fallback",
    )


def _is_phrase(text: str) -> bool:
    """A need phrase has at least two words: one word ("Docker", "training")
    matches nearly every company, so it can't show a need."""
    return len(text.split()) >= 2


def _not_hiring(queries: Iterable[str]) -> list[str]:
    """Without the searches about hiring, unless those are all there is."""
    queries = [str(q) for q in queries]
    return [q for q in queries if not _HIRING.search(q)] or queries


def _categories(
    proposed: TypePlan, allowed: frozenset[str], policy: CustomerSearchPolicy
) -> list[str]:
    asked = (c.strip().lower() for c in proposed.place_categories)
    return clean_terms(
        (c for c in asked if c in allowed),
        limit=policy.max_place_categories,
        max_chars=policy.max_term_chars,
    )


def _company_plan(type_id: str, proposed: TypePlan, policy: CustomerSearchPolicy) -> TypePlan:
    def clean(terms: Iterable[str], limit: int) -> list[str]:
        return clean_terms(terms, limit=limit, max_chars=policy.max_term_chars)

    if categories := _categories(proposed, COMPANY_CATEGORIES, policy):
        # A customer because of its trade. Job boards and saved posts would find
        # anyone with an accountant to hire, not accounting firms.
        return TypePlan(
            id=type_id,
            company_words=clean(proposed.company_words, policy.max_company_words),
            place_categories=categories,
            web_queries=clean(_not_hiring(proposed.web_queries), policy.max_web_queries),
        )
    return TypePlan(
        id=type_id,
        need_phrases=clean(
            (p for p in proposed.need_phrases if _is_phrase(str(p))), policy.max_need_phrases
        ),
        company_words=clean(proposed.company_words, policy.max_company_words),
        hiring_roles=clean(
            (r for r in proposed.hiring_roles if not is_general_role(str(r))),
            policy.max_hiring_roles,
        ),
        tech_terms=clean(
            (t for t in proposed.tech_terms if not is_general_technology(str(t))),
            policy.max_tech_terms,
        ),
        web_queries=clean(_not_hiring(proposed.web_queries), policy.max_web_queries),
    )


def _checked_type(
    customer_type: BriefCustomerType, proposed: TypePlan, policy: CustomerSearchPolicy
) -> TypePlan:
    """Keeps only the field that this kind of customer is searched by, and
    the buyers every kind has."""
    searched = _searched_by(customer_type, proposed, policy)
    buyers = clean_terms(
        proposed.buyer_titles, limit=policy.max_buyer_titles, max_chars=policy.max_term_chars
    )
    return searched.model_copy(update={"buyer_titles": buyers})


def _searched_by(
    customer_type: BriefCustomerType, proposed: TypePlan, policy: CustomerSearchPolicy
) -> TypePlan:
    if customer_type.kind == "company":
        return _company_plan(customer_type.id, proposed, policy)
    if customer_type.kind == "place":
        return TypePlan(
            id=customer_type.id, place_categories=_categories(proposed, PLACE_CATEGORIES, policy)
        )
    return TypePlan(
        id=customer_type.id,
        web_queries=clean_terms(
            proposed.web_queries, limit=policy.max_web_queries, max_chars=policy.max_term_chars
        ),
    )


def same_for_every_type(lists: Sequence[Sequence[str]]) -> bool:
    """Two or more types with the same buyers, in any order: a list written for
    the product, not for each kind of customer."""
    keys = {frozenset(title.casefold() for title in titles) for titles in lists}
    return len(lists) >= 2 and len(keys) == 1 and bool(next(iter(keys)))


def _without_shared_buyers(types: list[TypePlan]) -> list[TypePlan]:
    if not same_for_every_type([t.buyer_titles for t in types]):
        return types
    return [t.model_copy(update={"buyer_titles": []}) for t in types]


def buyers_by_type(brief: CustomerSearchBrief, plan: SearchPlan | None) -> dict[str, list[str]]:
    """Who to look for at each customer type. The founder's titles stand,
    unless every type got the same list: then each type takes the plan's own
    titles for it, and keeps the founder's where the plan has none."""
    given = {t.id: list(t.buyer_titles) for t in brief.customer_types}
    if plan is None or not same_for_every_type(list(given.values())):
        return given
    planned = {entry.id: entry.buyer_titles for entry in plan.customer_types}
    return {type_id: planned.get(type_id) or titles for type_id, titles in given.items()}


def _is_empty(plan: TypePlan) -> bool:
    """Nothing that can find a candidate. Company words and tech terms only
    raise the score of a company found another way, so they don't count."""
    return not (plan.need_phrases or plan.hiring_roles or plan.place_categories or plan.web_queries)


def _available(types: list[TypePlan], kinds: Mapping[str, str]) -> dict[str, bool]:
    """Which searches have something to search for. Each reads only its own
    kind of customer: places the types with map categories, communities only
    community and person types, the other five only company types."""
    company = [t for t in types if kinds[t.id] == "company"]
    return {
        searches.COMPETITOR_CUSTOMERS: True,
        searches.WEB_SEARCH: any(t.web_queries for t in company),
        searches.JOB_BOARDS: any(t.hiring_roles for t in company),
        searches.SAVED_DATA: any(t.need_phrases or t.hiring_roles for t in company),
        searches.GITHUB: any(t.tech_terms for t in company),
        searches.PLACES: any(t.place_categories for t in types),
        searches.COMMUNITIES: any(
            t.web_queries for t in types if kinds[t.id] in ("community", "person")
        ),
    }


def _is_covered(entry: TypePlan, kind: str, on: set[str]) -> bool:
    if kind == "company":
        return bool(
            (searches.WEB_SEARCH in on and entry.web_queries)
            or (searches.JOB_BOARDS in on and entry.hiring_roles)
            or (searches.SAVED_DATA in on and (entry.need_phrases or entry.hiring_roles))
            or (searches.GITHUB in on and entry.tech_terms)
            or (searches.PLACES in on and entry.place_categories)
        )
    if kind == "place":
        return bool(searches.PLACES in on and entry.place_categories)
    return bool(searches.COMMUNITIES in on and entry.web_queries)


def plan_searches(
    proposed: list[SearchChoice],
    types: list[TypePlan],
    brief: CustomerSearchBrief,
    policy: CustomerSearchPolicy,
) -> tuple[list[SearchChoice], list[TypePlan]]:
    """The seven searches, on or off, decided by these rules and not by the
    model: a search with nothing to search for is off, one the model forgot is
    on, and no customer type is left without a search."""
    kinds = {t.id: t.kind for t in brief.customer_types}
    asked: dict[str, SearchChoice] = {}
    for choice in proposed:
        if choice.name in searches.SEARCH_NAMES:
            asked.setdefault(choice.name, choice)
    available = _available(types, kinds)
    use = {
        name: available[name] and (asked[name].use if name in asked else True)
        for name in searches.SEARCH_NAMES
    }
    fixed: list[TypePlan] = []
    for entry in types:
        kind = kinds[entry.id]
        on = {name for name, value in use.items() if value}
        if entry.place_categories:
            # A place type can only be found by this search, and a company of a
            # trade mostly by it.
            use[searches.PLACES] = True
        if kind != "place" and not _is_covered(entry, kind, on):
            # Never leave a customer type unsearched: a plain web search, in
            # the founder's own words, covers any company, group or person.
            if not entry.web_queries:
                fallback = _fallback_type(
                    next(t for t in brief.customer_types if t.id == entry.id), brief, policy
                )
                entry = entry.model_copy(update={"web_queries": fallback.web_queries})
            use[searches.WEB_SEARCH if kind == "company" else searches.COMMUNITIES] = True
        fixed.append(entry)
    choices = [
        SearchChoice(
            name=name,
            use=use[name],
            why=(asked[name].why.strip()[:160] if name in asked else ""),
        )
        for name in searches.SEARCH_NAMES
    ]
    return choices, fixed


def check_plan(
    proposed: SearchPlan, brief: CustomerSearchBrief, policy: CustomerSearchPolicy
) -> SearchPlan:
    """One entry per customer type in the brief, in the brief's order. A type
    the model left out or left empty is planned from the founder's words;
    types the brief doesn't have are dropped."""
    by_id = {entry.id: entry for entry in proposed.customer_types}
    planned: list[TypePlan] = []
    for customer_type in brief.customer_types:
        entry = by_id.get(customer_type.id)
        checked = _checked_type(customer_type, entry, policy) if entry is not None else None
        if checked is None or _is_empty(checked):
            buyers = checked.buyer_titles if checked is not None else []
            fallback = _fallback_type(customer_type, brief, policy)
            checked = fallback.model_copy(update={"buyer_titles": buyers})
        planned.append(checked)
    planned = _without_shared_buyers(planned)
    competitor_queries = clean_terms(
        proposed.competitor_queries,
        limit=policy.max_competitor_queries,
        max_chars=policy.max_term_chars,
    )
    choices, planned = plan_searches(proposed.searches, planned, brief, policy)
    where = brief.where
    needs_city = bool(where.countries) and not where.cities
    return SearchPlan(
        cities=clean_terms(
            proposed.cities if needs_city and any(t.place_categories for t in planned) else [],
            limit=policy.max_place_cities,
            max_chars=policy.max_term_chars,
        ),
        competitor_queries=competitor_queries or _fallback_competitor_queries(brief, policy),
        customer_types=planned,
        searches=choices,
        source="model",
    )


def plan_notes(plan: SearchPlan, brief: CustomerSearchBrief) -> list[str]:
    """What the founder should know about the plan: place types nothing will
    be searched for."""
    names = {t.id: t.name for t in brief.customer_types}
    kinds = {t.id: t.kind for t in brief.customer_types}
    return [
        NO_PLACE_CATEGORY_NOTE.format(name=names[entry.id])
        for entry in plan.customer_types
        if kinds[entry.id] == "place" and not entry.place_categories
    ]
