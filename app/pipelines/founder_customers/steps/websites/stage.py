"""Between steps 5 and 6: a website for the companies found by name only, so
that step 6 can read it and step 7 can find a contact there. Free: the pages
that named them are read by our own fetcher, robots.txt first. No search, no
model."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Protocol

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.removed import REMOVED_COMPETITOR, REMOVED_OWN
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer
from app.pipelines.founder_customers.shared.ranking import in_turns
from app.pipelines.founder_customers.shared.text import domain_of
from app.pipelines.founder_customers.steps.websites.rules import linked_from, on_own_site

logger = logging.getLogger(__name__)


class LinkReader(Protocol):
    async def read_links(
        self, urls: Iterable[str], *, seconds: float
    ) -> Mapping[str, list[str]]: ...


class WebsiteStage:
    name = "websites"

    def __init__(self, links: LinkReader | None, policy: CustomerSearchPolicy) -> None:
        self._links = links
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        nameless = [c for c in state.customers if c.kind == "company" and not c.url]
        if not nameless:
            return
        found: dict[int, str] = {}
        for customer in nameless:
            if domain := on_own_site(customer.name, (p.url for p in customer.proof)):
                found[id(customer)] = domain
        rest = [c for c in nameless if id(c) not in found]
        pages = await self._read(rest)
        for customer in rest:
            links = [link for p in customer.proof for link in pages.get(p.url, [])]
            if domain := linked_from(customer.name, links):
                found[id(customer)] = domain
        state.usage["websites_found"] = len(found)
        state.usage["websites_wanted"] = len(nameless)
        self._apply(state, found)

    async def _read(self, customers: list[FoundCustomer]) -> Mapping[str, list[str]]:
        if self._links is None or not customers:
            return {}
        urls = list(dict.fromkeys(p.url for c in customers for p in c.proof))
        try:
            return await self._links.read_links(urls, seconds=self._policy.website_seconds)
        except Exception as exc:  # noqa: BLE001 - a website is a bonus
            logger.warning(
                "customer_search.website_links_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )
            return {}

    def _apply(self, state: SearchState, found: Mapping[int, str]) -> None:
        """A website can show that a name is the founder's own product, a
        competitor, or a company already on the list."""
        own = domain_of(state.brief.product.website)
        competitors = {domain_of(c.website) for c in state.competitors}
        seen = {domain_of(c.url) for c in state.customers if c.kind == "company" and c.url}
        kept: list[FoundCustomer] = []
        for customer in state.customers:
            domain = found.get(id(customer))
            if domain is None:
                kept.append(customer)
            elif domain == own:
                state.removed[REMOVED_OWN] += 1
            elif domain in competitors:
                state.removed[REMOVED_COMPETITOR] += 1
            elif domain not in seen:
                seen.add(domain)
                kept.append(customer.model_copy(update={"url": f"https://{domain}"}))
        state.customers = in_turns(kept)
