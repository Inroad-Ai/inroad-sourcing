"""One list: everything the searches found, made into at most
`max_candidates` companies, in this order. Repeats merge; clear mistakes are
removed; missing websites are found before anything is cut; two rows that
now share a website become one; own-data facts add to the score; the searches
take turns for the places. Free except for one web search per company whose
website is still missing."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import exception_fields
from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.removed import REMOVED_ALREADY_FOUND
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.db import company_leads as leads_db
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.schemas.customer_search import (
    FoundCustomer,
    FoundWith,
    Proof,
)
from app.pipelines.founder_customers.shared.ranking import in_turns
from app.pipelines.founder_customers.shared.text import domain_of, name_key
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.leads import (
    Candidate,
    merge,
    merge_same_site,
    remove_not_customers,
    why,
    with_website,
)
from app.pipelines.founder_customers.steps.companies.sources.base import CompanyType
from app.pipelines.founder_customers.steps.companies.stage import company_types
from app.pipelines.founder_customers.steps.one_list.rules import (
    choose,
    linked_from,
    on_own_site,
)

logger = logging.getLogger(__name__)

NONE_FOUND_NOTE = "No company customers were found in any source."


class LinkReader(Protocol):
    async def read_links(
        self, urls: Iterable[str], *, seconds: float
    ) -> Mapping[str, list[str]]: ...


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


def to_customer(candidate: Candidate, rank: int, *, max_found_with: int) -> FoundCustomer:
    return FoundCustomer(
        kind="company",
        name=candidate.name or candidate.domain or candidate.key,
        url=f"https://{candidate.domain}" if candidate.domain else None,
        customer_type=candidate.customer_type,
        why=why(candidate),
        rank=rank,
        proof=[Proof(quote=p.quote, url=p.url, date=p.date) for p in candidate.proofs],
        found_by=sorted(candidate.sources),
        found_with=[
            FoundWith(source=source, query=query)
            for source, query in candidate.found_with[:max_found_with]
        ],
        address=candidate.address,
        phone=candidate.phone,
    )


class OneListStage:
    name = "one_list"

    def __init__(
        self,
        boosts: OwnDataBoosts | None,
        links: LinkReader | None,
        website_search: WebSearch | None,
        policy: CustomerSearchPolicy,
    ) -> None:
        self._boosts = boosts
        self._links = links
        self._website_search = website_search
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        self._drop_already_found(state)
        types = company_types(state)
        if not types:
            return
        found = merge(state.leads, max_proofs=self._policy.max_proofs)
        state.candidates_seen += len(found)
        kept = self._remove_mistakes(state, found)
        kept = await self._find_websites(state, kept)
        kept = merge_same_site(kept, max_proofs=self._policy.max_proofs)
        kept = self._remove_mistakes(state, kept)
        if self._boosts is not None and kept:
            await self._boosts.apply(kept, types, self._policy)
        best = choose(
            kept,
            limit=self._policy.max_candidates,
            per_search=self._policy.max_per_search,
            max_from_customer_pages=self._policy.max_customer_page_candidates,
        )
        self._count(state, found, best)
        state.usage["shortlist_by_source"] = dict(Counter(s for c in best for s in c.sources))
        state.customers = in_turns(
            [
                *state.customers,
                *(
                    to_customer(c, i + 1, max_found_with=self._policy.max_found_with)
                    for i, c in enumerate(best)
                ),
            ]
        )
        if not best:
            state.notes.append(NONE_FOUND_NOTE)

    def _drop_already_found(self, state: SearchState) -> None:
        """Places and communities came in before this step; one the founder
        already has is matched by name, because many share a host (meetup.com)."""
        known = {name_key(n) for n in state.brief.already_found.names} - {""}
        if not known:
            return
        kept = [c for c in state.customers if name_key(c.name) not in known]
        if dropped := len(state.customers) - len(kept):
            state.removed[REMOVED_ALREADY_FOUND] += dropped
            state.customers = kept

    def _remove_mistakes(self, state: SearchState, candidates: list[Candidate]) -> list[Candidate]:
        product = state.brief.product
        kept, removed = remove_not_customers(
            candidates,
            own_domain=domain_of(product.website),
            own_name=product.name,
            competitor_domains=[c.website for c in state.competitors],
            competitor_names=[c.name for c in state.competitors],
            excluded_names=state.brief.exclude.companies,
            known_domains=state.brief.already_found.websites,
            known_names=state.brief.already_found.names,
        )
        state.removed.update(removed)
        return kept

    async def _find_websites(
        self, state: SearchState, candidates: list[Candidate]
    ) -> list[Candidate]:
        """A website for companies found by name only, before anything is cut.
        It is never guessed: a page that named the company is on its own site,
        or links to it, or a web search for "<name> official website" returns
        a domain that is the name. Anything else stays without one."""
        missing = [c for c in candidates if not c.domain and c.name]
        if not missing:
            return candidates
        domains: dict[str, str] = {}
        for candidate in missing:
            if domain := on_own_site(candidate.name or "", (p.url for p in candidate.proofs)):
                domains[candidate.key] = domain
        rest = [c for c in missing if c.key not in domains]
        domains |= await self._from_linking_pages(rest)
        rest = [c for c in missing if c.key not in domains]
        domains |= await self._from_search(rest)
        state.usage["websites_found"] = len(domains)
        state.usage["websites_wanted"] = len(missing)
        return [with_website(c, domains[c.key]) if c.key in domains else c for c in candidates]

    async def _from_linking_pages(self, candidates: list[Candidate]) -> dict[str, str]:
        if self._links is None or not candidates:
            return {}
        urls = list(dict.fromkeys(p.url for c in candidates for p in c.proofs))
        try:
            pages = await self._links.read_links(urls, seconds=self._policy.website_seconds)
        except Exception as exc:  # noqa: BLE001 - a website is a bonus
            logger.warning(
                "customer_search.website_links_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )
            return {}
        found: dict[str, str] = {}
        for candidate in candidates:
            links = [link for p in candidate.proofs for link in pages.get(p.url, [])]
            if domain := linked_from(candidate.name or "", links):
                found[candidate.key] = domain
        return found

    async def _from_search(self, candidates: list[Candidate]) -> dict[str, str]:
        if self._website_search is None or not candidates:
            return {}
        best_first = sorted(candidates, key=lambda c: -c.score)
        chosen = best_first[: self._policy.max_website_searches]
        # All at the same time: they don't depend on each other. A search that
        # fails costs only its own company.
        answers = await asyncio.gather(
            *(self._website_search.search(f"{c.name or ''} official website") for c in chosen),
            return_exceptions=True,
        )
        found: dict[str, str] = {}
        for candidate, hits in zip(chosen, answers, strict=True):
            if isinstance(hits, BaseException):
                continue
            if domain := on_own_site(candidate.name or "", (hit.url for hit in hits)):
                found[candidate.key] = domain
        return found

    def _count(self, state: SearchState, found: list[Candidate], best: list[Candidate]) -> None:
        """Per search: the leads it gave, the companies left after merging
        repeats, and the places it holds on the list. For comparing runs."""
        leads = Counter(searches.search_of(lead.source) for lead in state.leads)
        merged = Counter(s for c in found for s in {searches.search_of(x) for x in c.sources})
        listed = Counter(s for c in best for s in {searches.search_of(x) for x in c.sources})
        state.usage["searches"] = {
            name: {"found": leads[name], "merged": merged[name], "listed": listed[name]}
            for name in searches.SEARCH_NAMES
        }
