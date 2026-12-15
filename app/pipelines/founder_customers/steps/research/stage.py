"""Step 6: research and decide. Every shortlisted customer's own website is
read once, in code, all at the same time. Then one model call gets all of
them together and says for each: keep or remove, and why. Code checks every
quote before it is shown. If the model is unavailable the list stays as it
was, and the result says so."""

from __future__ import annotations

import logging
import re

from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCustomer,
)
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.schemas.verdicts import Verdicts
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.shared.ranking import in_turns
from app.pipelines.founder_customers.shared.text import domain_of, name_key
from app.pipelines.founder_customers.steps.research import prompt
from app.pipelines.founder_customers.steps.research.facts import best_lines, head, stems
from app.pipelines.founder_customers.steps.research.page_text import PageText
from app.pipelines.founder_customers.steps.research.prompt import CustomerFacts
from app.pipelines.founder_customers.steps.research.rules import decide
from app.pipelines.founder_customers.steps.research.site_reader import Sites

logger = logging.getLogger(__name__)

_TITLE_BREAK = re.compile(r"\s+[|\\/\-–—•·:]\s+|:\s+")
MAX_SITE_NAME_CHARS = 40

NOT_CHECKED_NOTE = (
    "The customers were not checked one by one, because the model was unavailable. "
    "Some may not fit."
)
SOME_NOT_CHECKED_NOTE = "{count} customers were not checked, so they come last."
NONE_LEFT_NOTE = "Customers were found, but none of them fits the product."


def wanted_words(brief: CustomerSearchBrief, plan: SearchPlan | None) -> dict[str, set[str]]:
    """Per customer type: the words that make a line of a website matter."""
    product = brief.product
    common = [product.category, product.one_liner, *product.works_with]
    planned = {entry.id: entry for entry in plan.customer_types} if plan is not None else {}
    words: dict[str, set[str]] = {}
    for t in brief.customer_types:
        phrases = [*common, t.name, t.description, *t.signals]
        if (entry := planned.get(t.id)) is not None:
            phrases += [*entry.need_phrases, *entry.company_words, *entry.tech_terms]
        words[t.id] = stems(phrases)
    return words


def with_site_name(customer: FoundCustomer, pages: list[PageText]) -> FoundCustomer:
    """A company known only by its domain ("okta.com") takes the name its own
    site declares or its title starts or ends with, when that clearly says
    the same as the domain."""
    domain = domain_of(customer.url)
    if domain is None or customer.name.casefold() != domain or not pages:
        return customer
    stem = name_key(domain.split(".", 1)[0])
    parts = [part.strip() for part in _TITLE_BREAK.split(pages[0].title)]
    for name in (pages[0].site_name, *parts):
        key = name_key(name)
        if len(key) >= 3 and len(name) <= MAX_SITE_NAME_CHARS and (key == stem or stem in key):
            return customer.model_copy(update={"name": name})
    return customer


class ResearchStage:
    name = "research"

    def __init__(
        self,
        sites: Sites | None,
        llm: StructuredLLMProvider | None,
        policy: CustomerSearchPolicy,
    ) -> None:
        self._sites = sites
        self._llm = llm
        self._policy = policy

    async def run(self, state: SearchState) -> None:
        if not state.customers:
            return
        if self._llm is None:
            # Nothing could judge the pages, so don't read them.
            state.notes.append(NOT_CHECKED_NOTE)
            self._finish(state, state.customers)
            return
        numbered = dict(enumerate(state.customers, start=1))
        pages = await self._read(numbered)
        state.pages = {numbered[n].url or "": read for n, read in pages.items()}
        words = wanted_words(state.brief, state.plan)
        facts = []
        for number, customer in numbered.items():
            read = pages.get(number, [])
            customer = with_site_name(customer, read)
            lines = best_lines(
                read,
                words.get(customer.customer_type, set()),
                max_chars=self._policy.max_chars_per_customer,
            )
            heads = list(dict.fromkeys(h for h in (head(page) for page in read) if h))
            facts.append(CustomerFacts(number, customer, tuple([*heads, *lines])))

        system = prompt.system_prompt(self._policy)
        data, sent = prompt.source_data(
            state.brief,
            state.competitors,
            facts,
            max_bytes=data_room(system, Verdicts, max_input=self._policy.decide_max_input),
        )
        try:
            answer = await ask(
                self._llm,
                system_prompt=system,
                source_data=data,
                schema=Verdicts,
                rate_limit_wait=self._policy.rate_limit_wait_seconds,
            )
        except LLMError as exc:
            logger.warning(
                "customer_search.decide_model_failed", extra={"extra_fields": {"code": exc.code}}
            )
            state.notes.append(NOT_CHECKED_NOTE)
            self._finish(state, [f.customer for f in facts])
            return
        kept, removed, missing = decide(
            sent,
            answer.customers,
            pages=pages,
            excluded_kinds=state.brief.exclude.kinds,
            max_quote_chars=self._policy.max_quote_chars,
            max_proofs=self._policy.max_proofs,
            giant_staff=self._policy.giant_staff,
        )
        # Any that didn't fit in the call come after everything checked.
        unsent = [f.customer for f in facts[len(sent) :]]
        kept += [c.model_copy(update={"rank": len(kept) + i + 1}) for i, c in enumerate(unsent)]
        state.removed.update(removed)
        state.usage["customers_checked"] = len(sent) - missing
        if missing + len(unsent):
            state.notes.append(SOME_NOT_CHECKED_NOTE.format(count=missing + len(unsent)))
        if not kept:
            state.notes.append(NONE_LEFT_NOTE)
        self._finish(state, kept)

    async def _read(self, numbered: dict[int, FoundCustomer]) -> dict[int, list[PageText]]:
        if self._sites is None:
            return {}
        urls = {number: c.url for number, c in numbered.items() if c.url}
        return await self._sites.read_all(urls, seconds=self._policy.research_seconds)

    def _finish(self, state: SearchState, customers: list[FoundCustomer]) -> None:
        state.customers = in_turns(customers, limit_per_kind=self._policy.max_customers_per_kind)
