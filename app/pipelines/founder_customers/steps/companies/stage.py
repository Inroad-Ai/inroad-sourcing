"""Company customer candidates. Every source searches at
once with the plan's lists for company types; their leads merge into one
candidate per company, the founder's own product, competitors and excluded
companies are dropped, own-data facts (funding, portfolios, company words)
add to the score, and the best are kept."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import exception_fields
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.db import company_leads as leads_db
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer, Proof
from app.pipelines.founder_customers.shared.text import domain_of
from app.pipelines.founder_customers.steps.companies.leads import (
    SOURCE_NAMES,
    Candidate,
    Lead,
    merge,
    ranked,
    remove_not_customers,
    why,
)
from app.pipelines.founder_customers.steps.companies.sources.base import (
    CompanyType,
    LeadContext,
    LeadSource,
)

logger = logging.getLogger(__name__)

NONE_FOUND_NOTE = "No company customers were found in any source."
SOURCE_FAILED_NOTE = "Some sources could not be searched this time: {names}."
MODEL_FAILED_NOTE = (
    "Companies named on the web and on competitors' customer pages could not be read, "
    "because the model was unavailable."
)


def company_types(state: SearchState) -> list[CompanyType]:
    if state.plan is None:
        return []
    plans = {entry.id: entry for entry in state.plan.customer_types}
    return [
        CompanyType(t.id, t.name, t.description, plans[t.id])
        for t in state.brief.customer_types
        if t.kind == "company" and t.id in plans
    ]


class OwnDataBoosts:
    """Funding in the window, a place in an investor's portfolio, and a
    YC/BetaList description with the company words: each adds to a score."""

    def __init__(self, sessions: Sessions) -> None:
        self._sessions = sessions

    async def apply(
        self,
        candidates: Sequence[Candidate],
        types: Sequence[CompanyType],
        policy: CustomerSearchPolicy,
    ) -> None:
        domains = [c.domain for c in candidates if c.domain]
        words = list(dict.fromkeys(w for t in types for w in t.plan.company_words))
        since = (datetime.now(UTC) - timedelta(days=policy.funding_window_days)).date()
        try:
            async with self._sessions() as db:
                funded = await leads_db.funded(db, domains=domains, since=since)
                listed = await leads_db.in_portfolios(db, domains=domains)
                described = await leads_db.described_as(db, domains=domains, words=words)
        except SQLAlchemyError as exc:
            logger.warning(
                "customer_search.boosts_failed", extra={"extra_fields": exception_fields(exc)}
            )
            return
        for candidate in candidates:
            candidate.funded = candidate.domain in funded
            candidate.in_portfolio = candidate.domain in listed
            candidate.company_words = candidate.domain in described


def to_customer(candidate: Candidate, rank: int) -> FoundCustomer:
    return FoundCustomer(
        kind="company",
        name=candidate.name or candidate.domain or candidate.key,
        url=f"https://{candidate.domain}" if candidate.domain else None,
        customer_type=candidate.customer_type,
        why=why(candidate),
        rank=rank,
        proof=[Proof(quote=p.quote, url=p.url, date=p.date) for p in candidate.proofs],
        found_by=sorted(candidate.sources),
    )


class CandidateStage:
    name = "companies"

    def __init__(
        self,
        sources: Sequence[LeadSource],
        boosts: OwnDataBoosts | None,
        policy: CustomerSearchPolicy,
    ) -> None:
        self._sources = list(sources)
        self._boosts = boosts
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        types = company_types(state)
        if not types:
            return
        where = state.brief.where
        context = LeadContext(
            brief=state.brief,
            types=types,
            competitors=state.competitors,
            countries=list(where.countries) if where.scope != "worldwide" else [],
            policy=self._policy,
        )
        found = await asyncio.gather(*(self._find(source, context) for source in self._sources))
        leads: list[Lead] = [lead for batch in found for lead in batch]
        state.usage["leads_by_source"] = dict(Counter(lead.source for lead in leads))
        self._notes(state)

        candidates = merge(leads, max_proofs=self._policy.max_proofs)
        state.candidates_seen += len(candidates)
        product = state.brief.product
        kept, removed = remove_not_customers(
            candidates,
            own_domain=domain_of(product.website),
            own_name=product.name,
            competitor_domains=[c.website for c in state.competitors],
            competitor_names=[c.name for c in state.competitors],
            excluded_names=state.brief.exclude.companies,
        )
        state.removed.update(removed)
        if self._boosts is not None and kept:
            await self._boosts.apply(kept, types, self._policy)
        best = ranked(
            kept,
            self._policy.max_candidates,
            max_from_customer_pages=self._policy.max_customer_page_candidates,
        )
        state.usage["shortlist_by_source"] = dict(Counter(s for c in best for s in c.sources))
        state.customers += [to_customer(c, i + 1) for i, c in enumerate(best)]
        if not best:
            state.notes.append(NONE_FOUND_NOTE)

    async def _find(self, source: LeadSource, context: LeadContext) -> list[Lead]:
        """A source that breaks costs only its own leads, never the search."""
        try:
            return await source.find(context)
        except Exception as exc:  # noqa: BLE001
            source.failed = True
            logger.warning(
                "customer_search.source_crashed",
                extra={"extra_fields": {"source": source.name, "error": type(exc).__name__}},
            )
            return []

    def _notes(self, state: SearchState) -> None:
        failed = [s.name for s in self._sources if s.failed]
        if failed:
            names = ", ".join(SOURCE_NAMES.get(n, n) for n in failed)
            state.notes.append(SOURCE_FAILED_NOTE.format(names=names))
        if any(getattr(s, "model_failed", False) for s in self._sources):
            state.notes.append(MODEL_FAILED_NOTE)
