"""Turns the model's plan into one the later stages can trust, and builds a
plan from the founder's own words when the model is unavailable. Pure: no
network, no model, no database."""

from __future__ import annotations

import re
from collections.abc import Iterable

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.customer_search import (
    BriefCustomerType,
    CustomerSearchBrief,
)
from app.pipelines.founder_customers.schemas.plan import SearchPlan, TypePlan
from app.pipelines.founder_customers.shared.text import clean_terms
from app.pipelines.founder_customers.steps.plan.place_categories import PLACE_CATEGORIES

# Company discovery already searches job boards for the plan's roles, so a
# web search about hiring would pay for the same companies twice.
_HIRING = re.compile(
    r"\b(hir(?:e|es|ing)|recruit(?:s|ing|ment)?|jobs?|vacanc(?:y|ies)|careers?)\b", re.IGNORECASE
)

NO_PLACE_CATEGORY_NOTE = 'No place category fits "{name}", so places of that type are not searched.'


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
        # A category can't be guessed from free text without the model.
        return TypePlan(id=customer_type.id)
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
    return SearchPlan(
        competitor_queries=_fallback_competitor_queries(brief, policy),
        customer_types=[_fallback_type(t, brief, policy) for t in brief.customer_types],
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


def _company_plan(type_id: str, proposed: TypePlan, policy: CustomerSearchPolicy) -> TypePlan:
    def clean(terms: Iterable[str], limit: int) -> list[str]:
        return clean_terms(terms, limit=limit, max_chars=policy.max_term_chars)

    return TypePlan(
        id=type_id,
        need_phrases=clean(
            (p for p in proposed.need_phrases if _is_phrase(str(p))), policy.max_need_phrases
        ),
        company_words=clean(proposed.company_words, policy.max_company_words),
        hiring_roles=clean(proposed.hiring_roles, policy.max_hiring_roles),
        tech_terms=clean(proposed.tech_terms, policy.max_tech_terms),
        web_queries=clean(_not_hiring(proposed.web_queries), policy.max_web_queries),
    )


def _checked_type(
    customer_type: BriefCustomerType, proposed: TypePlan, policy: CustomerSearchPolicy
) -> TypePlan:
    """Keeps only the field that this kind of customer is searched by."""
    if customer_type.kind == "company":
        return _company_plan(customer_type.id, proposed, policy)
    if customer_type.kind == "place":
        categories = [c.strip().lower() for c in proposed.place_categories]
        return TypePlan(
            id=customer_type.id,
            place_categories=clean_terms(
                (c for c in categories if c in PLACE_CATEGORIES),
                limit=policy.max_place_categories,
                max_chars=policy.max_term_chars,
            ),
        )
    return TypePlan(
        id=customer_type.id,
        web_queries=clean_terms(
            proposed.web_queries, limit=policy.max_web_queries, max_chars=policy.max_term_chars
        ),
    )


def _is_empty(plan: TypePlan) -> bool:
    """Nothing that can find a candidate. Company words and tech terms only
    raise the score of a company found another way, so they don't count."""
    return not (plan.need_phrases or plan.hiring_roles or plan.place_categories or plan.web_queries)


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
            checked = _fallback_type(customer_type, brief, policy)
        planned.append(checked)
    competitor_queries = clean_terms(
        proposed.competitor_queries,
        limit=policy.max_competitor_queries,
        max_chars=policy.max_term_chars,
    )
    return SearchPlan(
        competitor_queries=competitor_queries or _fallback_competitor_queries(brief, policy),
        customer_types=planned,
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
