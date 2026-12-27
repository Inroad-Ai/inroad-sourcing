"""Step 6: research and decide. Every shortlisted customer's own website is
read once, in code, all at the same time. Then one model call gets all of
them together and says for each: keep or remove, and why. Code checks every
quote before it is shown. If the model is unavailable the list stays as it
was, and the result says so."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter

from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.removed import REMOVED_OVER_LIMIT
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCustomer,
)
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.schemas.verdicts import Verdict, Verdicts
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.shared.ranking import in_turns
from app.pipelines.founder_customers.shared.text import domain_of, name_key
from app.pipelines.founder_customers.steps.plan.rules import buyers_by_type
from app.pipelines.founder_customers.steps.research import prompt
from app.pipelines.founder_customers.steps.research.facts import best_lines, head, stems
from app.pipelines.founder_customers.steps.research.page_text import PageText
from app.pipelines.founder_customers.steps.research.people import (
    PEOPLE_OFF_NOTE,
    CompanyStaff,
    PeopleReader,
)
from app.pipelines.founder_customers.steps.research.prompt import CustomerFacts
from app.pipelines.founder_customers.steps.research.rules import (
    decide,
    ordered_staff,
    with_people,
    with_real_proof,
)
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
        people: PeopleReader | None = None,
    ) -> None:
        self._sites = sites
        self._llm = llm
        self._policy = policy
        self._people = people

    async def run(self, state: SearchState) -> None:
        if not state.customers:
            return
        if self._llm is None:
            # Nothing could judge the pages, so don't read them.
            state.notes.append(NOT_CHECKED_NOTE)
            self._finish(state, state.customers)
            return
        if self._people is not None and not self._people.available:
            state.notes.append(PEOPLE_OFF_NOTE)
        numbered = dict(enumerate(state.customers, start=1))
        first, rest = self._waves(numbered)
        first_facts, pages = await self._facts(first, state)
        if rest:
            # The first wave is decided and shown while the rest are read.
            first_asked, (rest_facts, rest_pages) = await asyncio.gather(
                self._ask_and_show(first_facts, pages, state), self._facts(rest, state)
            )
            pages |= rest_pages
            rest_asked = await asyncio.gather(
                *(self._ask(batch, state) for batch in self._batches(rest_facts))
            )
            asked = [first_asked, *rest_asked]
            facts = first_facts + rest_facts
        else:
            facts = first_facts
            asked = list(
                await asyncio.gather(*(self._ask(batch, state) for batch in self._batches(facts)))
            )
        sent = [f for batch_sent, _ in asked for f in batch_sent]
        answered = [verdicts for _, verdicts in asked if verdicts is not None]
        sent_numbers = {f.number for f in sent}
        unsent = [f.customer for f in facts if f.number not in sent_numbers]
        if not answered:
            state.notes.append(NOT_CHECKED_NOTE)
            self._finish(state, [f.customer for f in facts])
            return
        kept, removed, missing = self._decide(
            sent, [verdict for verdicts in answered for verdict in verdicts], pages, state
        )
        # Any that didn't fit in a call come after everything checked.
        kept += [c.model_copy(update={"rank": len(kept) + i + 1}) for i, c in enumerate(unsent)]
        state.removed.update(removed)
        state.usage["customers_checked"] = len(sent) - missing
        if missing + len(unsent):
            state.notes.append(SOME_NOT_CHECKED_NOTE.format(count=missing + len(unsent)))
        if not kept:
            state.notes.append(NONE_LEFT_NOTE)
        self._finish(state, kept)

    def _waves(
        self, numbered: dict[int, FoundCustomer]
    ) -> tuple[dict[int, FoundCustomer], dict[int, FoundCustomer]]:
        """The best `first_wave` customers, and the rest. One wave when the
        list is small, or when the rest would need two calls of their own."""
        size = self._policy.first_wave
        rest_count = len(numbered) - size
        if size <= 0 or rest_count <= 0 or rest_count > self._policy.decide_batch:
            return numbered, {}
        first = {n: c for n, c in numbered.items() if n <= size}
        return first, {n: c for n, c in numbered.items() if n > size}

    async def _facts(
        self, wave: dict[int, FoundCustomer], state: SearchState
    ) -> tuple[list[CustomerFacts], dict[int, list[PageText]]]:
        """Reads one wave's sites and people, and what the model is shown."""
        pages, staff = await asyncio.gather(self._read(wave), self._read_people(wave))
        state.pages |= {wave[n].url or "": read for n, read in pages.items()}
        words = wanted_words(state.brief, state.plan)
        buyers = buyers_by_type(state.brief, state.plan)
        facts = []
        for number, customer in wave.items():
            read = pages.get(number, [])
            customer = with_site_name(customer, read)
            customer = with_people(customer, staff.get(number))
            lines = best_lines(
                read,
                words.get(customer.customer_type, set()),
                max_chars=self._policy.max_chars_per_customer,
            )
            heads = list(dict.fromkeys(h for h in (head(page) for page in read) if h))
            company = staff.get(number)
            facts.append(
                CustomerFacts(
                    number,
                    customer,
                    tuple([*heads, *lines]),
                    people=ordered_staff(
                        company.staff if company else (),
                        buyers.get(customer.customer_type, []),
                        limit=self._policy.max_staff_per_customer,
                    ),
                    shared_inbox=bool(company and company.shared_inbox),
                )
            )
        return facts, pages

    async def _ask_and_show(
        self, batch: list[CustomerFacts], pages: dict[int, list[PageText]], state: SearchState
    ) -> tuple[list[CustomerFacts], list[Verdict] | None]:
        """Asks for one wave and shows the ones kept. Removed counts wait for
        the final decision over every wave."""
        sent, verdicts = await self._ask(batch, state)
        if verdicts is not None:
            kept, _, _ = self._decide(sent, verdicts, pages, state)
            if kept:
                await state.preview(self._shown(kept))
        return sent, verdicts

    def _decide(
        self,
        sent: list[CustomerFacts],
        verdicts: list[Verdict],
        pages: dict[int, list[PageText]],
        state: SearchState,
    ) -> tuple[list[FoundCustomer], Counter[str], int]:
        return decide(
            sent,
            verdicts,
            pages=pages,
            excluded_kinds=state.brief.exclude.kinds,
            max_quote_chars=self._policy.max_quote_chars,
            max_proofs=self._policy.max_proofs,
            giant_staff=self._policy.giant_staff,
            product=state.brief.product,
            customer_types=state.brief.customer_types,
        )

    def _batches(self, facts: list[CustomerFacts]) -> list[list[CustomerFacts]]:
        """One call up to `decide_batch` customers; more are split evenly into
        two calls that run at the same time."""
        if len(facts) <= self._policy.decide_batch:
            return [facts]
        half = -(-len(facts) // 2)
        return [facts[:half], facts[half:]]

    async def _ask(
        self, batch: list[CustomerFacts], state: SearchState
    ) -> tuple[list[CustomerFacts], list[Verdict] | None]:
        """One call for one batch: who it showed the model and what the model
        said, or None when the call failed. One batch failing costs only its
        own customers."""
        assert self._llm is not None
        system = prompt.system_prompt(self._policy)
        data, sent = prompt.source_data(
            state.brief,
            state.competitors,
            batch,
            max_bytes=data_room(system, Verdicts, max_input=self._policy.decide_max_input),
            buyers=buyers_by_type(state.brief, state.plan),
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
            return sent, None
        return sent, answer.customers

    async def _read(self, numbered: dict[int, FoundCustomer]) -> dict[int, list[PageText]]:
        if self._sites is None:
            return {}
        urls = {number: c.url for number, c in numbered.items() if c.url}
        return await self._sites.read_all(urls, seconds=self._policy.research_seconds)

    async def _read_people(self, numbered: dict[int, FoundCustomer]) -> dict[int, CompanyStaff]:
        """The people of every company and place with its own website. Nothing
        here fails the search."""
        if self._people is None or not self._people.available:
            return {}
        domains = {
            number: domain
            for number, c in numbered.items()
            if c.kind in ("company", "place") and (domain := domain_of(c.url))
        }
        return await self._people.read_all(domains, seconds=self._policy.people_seconds)

    def _shown(self, customers: list[FoundCustomer]) -> list[FoundCustomer]:
        """What the founder sees, both mid-search and at the end: only real
        proof, then in turns by kind."""
        proved = [with_real_proof(c) for c in customers]
        return in_turns(proved, limit_per_kind=self._policy.max_customers_per_kind)

    def _finish(self, state: SearchState, customers: list[FoundCustomer]) -> None:
        shown = self._shown(customers)
        if cut := len(customers) - len(shown):
            state.removed[REMOVED_OVER_LIMIT] += cut
        state.customers = shown
