"""Step 6: research and decide. Every shortlisted customer's own website is
read once, in code, all at the same time. Then one model call gets them
together and says for each: keep or remove, and why. The best ones already
read are decided first and shown while the others are still being read. Code
checks every quote before it is shown. If the model is unavailable the list
stays as it was, and the result says so."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter

from app.domain.llm import LLMError, StructuredLLMProvider
from app.pipelines.founder_customers.core import early
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.removed import REMOVED_OVER_LIMIT
from app.pipelines.founder_customers.core.state import SearchState, known_competitors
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
    OnCompany,
    PeopleReader,
    staff_here,
)
from app.pipelines.founder_customers.steps.research.prompt import CustomerFacts
from app.pipelines.founder_customers.steps.research.rules import (
    decide,
    ordered_staff,
    with_people,
    with_real_proof,
)
from app.pipelines.founder_customers.steps.research.site_reader import OnSite, Sites

logger = logging.getLogger(__name__)

_TITLE_BREAK = re.compile(r"\s+[|\\/\-–—•·:]\s+|:\s+")
MAX_SITE_NAME_CHARS = 40

NOT_CHECKED_NOTE = (
    "The customers were not checked one by one, because the model was unavailable. "
    "Some may not fit."
)
NONE_LEFT_NOTE = "Customers were found, but none of them fits the product."

# Who one call showed the model, and what it said (None when it failed).
Asked = tuple[list[CustomerFacts], list[Verdict] | None]


def _timing(name: str, started: float) -> dict[str, object]:
    return {"stage": name, "ms": round((time.perf_counter() - started) * 1000)}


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
        phrases += [word for rule in brief.rules for word in rule.words]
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


def _unchecked(customer: FoundCustomer) -> FoundCustomer:
    return customer.model_copy(update={"checked": False})


class Arrivals:
    """What has been read so far, and which customers have everything they
    were going to get: their site and their people, read or given up on."""

    def __init__(self, numbers: list[int], sites: set[int], people: set[int]) -> None:
        self.pages: dict[int, list[PageText]] = {}
        self.staff: dict[int, CompanyStaff] = {}
        self._numbers = numbers
        self._sites = set(sites)
        self._people = set(people)
        self.changed = asyncio.Event()

    def site(self, number: int, pages: list[PageText]) -> None:
        if pages:
            self.pages[number] = pages
        self._sites.discard(number)
        self.changed.set()

    def company(self, number: int, staff: CompanyStaff | None) -> None:
        if staff is not None:
            self.staff[number] = staff
        self._people.discard(number)
        self.changed.set()

    def ready(self) -> list[int]:
        """Best ranked first."""
        return [n for n in self._numbers if n not in self._sites and n not in self._people]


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
            self._finish(state, [_unchecked(c) for c in state.customers])
            return
        if self._people is not None and not self._people.available:
            state.notes.append(PEOPLE_OFF_NOTE)
        numbered = dict(enumerate(state.customers, start=1))
        if self._has_first_wave(len(numbered)):
            facts, pages, asked = await self._in_waves(numbered, state)
        else:
            pages, staff = await asyncio.gather(self._read(numbered), self._read_people(numbered))
            facts = self._facts(numbered, pages, staff, state)
            asked = await self._ask_all(facts, state)
        sent = sorted((f for batch_sent, _ in asked for f in batch_sent), key=lambda f: f.number)
        answered = [verdicts for _, verdicts in asked if verdicts is not None]
        sent_numbers = {f.number for f in sent}
        unsent = [f.customer for f in facts if f.number not in sent_numbers]
        if not answered:
            state.notes.append(NOT_CHECKED_NOTE)
            self._finish(state, [_unchecked(f.customer) for f in facts])
            return
        kept, removed, missing = self._decide(
            sent, [verdict for verdicts in answered for verdict in verdicts], pages, state
        )
        # Any that didn't fit in a call come after everything checked.
        kept += [
            _unchecked(c).model_copy(update={"rank": len(kept) + i + 1})
            for i, c in enumerate(unsent)
        ]
        state.removed.update(removed)
        state.usage["customers_checked"] = len(sent) - missing
        state.usage["customers_not_checked"] = missing + len(unsent)
        if not kept:
            state.notes.append(NONE_LEFT_NOTE)
        self._finish(state, kept)

    def _has_first_wave(self, count: int) -> bool:
        """Not when the list is small, or when the rest would need two calls
        of their own."""
        size = self._policy.first_wave
        return size > 0 and 0 < count - size <= self._policy.decide_batch

    async def _in_waves(
        self, numbered: dict[int, FoundCustomer], state: SearchState
    ) -> tuple[list[CustomerFacts], dict[int, list[PageText]], list[Asked]]:
        """Every site and company is read in one go, best ranked first. The
        first wave is decided and shown as soon as it is read, and the rest as
        soon as they are, without waiting for the first answer."""
        started = time.perf_counter()
        arrivals = Arrivals(
            list(numbered),
            sites=set(self._urls(numbered)) if self._sites is not None else set(),
            people=set(self._domains(numbered)),
        )
        # Both waves share one window, so it is as long as two were.
        reading = asyncio.ensure_future(
            asyncio.gather(
                self._read(numbered, arrivals.site, windows=2),
                self._read_people(numbered, arrivals.company, windows=2),
            )
        )
        first_asking: asyncio.Task[Asked] | None = None
        try:
            numbers = await self._first_wave(len(numbered), arrivals, reading)
            state.timings.append(_timing("first_wave_read", started))
            first = {n: numbered[n] for n in numbers}
            first_facts = self._facts(first, arrivals.pages, arrivals.staff, state)
            pages = {n: arrivals.pages[n] for n in numbers if n in arrivals.pages}

            async def show_first() -> Asked:
                asked = await self._ask_and_show(first_facts, pages, state)
                state.timings.append(_timing("first_wave", started))
                return asked

            first_asking = asyncio.create_task(show_first())
            all_pages, staff = await reading
            rest = {n: c for n, c in numbered.items() if n not in first}
            rest_facts = self._facts(rest, all_pages, staff, state)
            rest_asked = await self._ask_all(rest_facts, state)
            asked = [await first_asking, *rest_asked]
        finally:
            # A search stopped half way leaves no read or call running.
            unfinished: list[asyncio.Future] = [reading]
            if first_asking is not None:
                unfinished.append(first_asking)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        # Ranked order, whichever wave a customer ended up in.
        facts = sorted([*first_facts, *rest_facts], key=lambda f: f.number)
        return facts, pages | all_pages, asked

    async def _first_wave(
        self, count: int, arrivals: Arrivals, reading: asyncio.Future
    ) -> list[int]:
        """The best `first_wave` customers, once all of them are read. After
        `first_wave_read_seconds`, the best that are read take their places,
        so one slow site holds nobody up."""
        size = self._policy.first_wave
        top = set(range(1, size + 1))
        # Enough to be worth a call, and to leave the rest one call.
        enough = max(min(self._policy.first_wave_min, size), count - self._policy.decide_batch)
        loop = asyncio.get_running_loop()
        limit = loop.time() + self._policy.first_wave_read_seconds
        while not reading.done():
            arrivals.changed.clear()
            ready = arrivals.ready()
            left = limit - loop.time()
            if top <= set(ready) or (left <= 0 and len(ready) >= enough):
                return ready[:size]
            changed = asyncio.create_task(arrivals.changed.wait())
            try:
                await asyncio.wait(
                    [changed, reading],
                    timeout=left if left > 0 else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                changed.cancel()
        # Everything that was going to be read has been.
        pages, staff = reading.result()
        arrivals.pages.update(pages)
        arrivals.staff.update(staff)
        return list(range(1, size + 1))

    def _facts(
        self,
        wave: dict[int, FoundCustomer],
        pages: dict[int, list[PageText]],
        staff: dict[int, CompanyStaff],
        state: SearchState,
    ) -> list[CustomerFacts]:
        """What the model is shown about one wave."""
        state.pages |= {wave[n].url or "": read for n, read in pages.items() if n in wave}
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
                dates=any(rule.within_days for rule in state.brief.rules),
            )
            heads = list(dict.fromkeys(h for h in (head(page) for page in read) if h))
            company = staff.get(number)
            site = (domain_of(customer.url) or "").split(".", 1)[0]
            facts.append(
                CustomerFacts(
                    number,
                    customer,
                    tuple([*heads, *lines]),
                    people=ordered_staff(
                        staff_here(company, [customer.name, site]),
                        buyers.get(customer.customer_type, []),
                        limit=self._policy.max_staff_per_customer,
                    ),
                    shared_inbox=bool(company and company.shared_inbox),
                )
            )
        return facts

    async def _ask_all(self, facts: list[CustomerFacts], state: SearchState) -> list[Asked]:
        return list(
            await asyncio.gather(
                *(self._ask(batch, state) for batch in self._batches(facts, state.brief))
            )
        )

    async def _ask_and_show(
        self, batch: list[CustomerFacts], pages: dict[int, list[PageText]], state: SearchState
    ) -> tuple[list[CustomerFacts], list[Verdict] | None]:
        """Asks for one wave and shows the ones kept. Removed counts wait for
        the final decision over every wave."""
        sent, verdicts = await self._ask(batch, state)
        if verdicts is not None:
            kept, _, _ = self._decide(sent, verdicts, pages, state)
            await early.decided(state, [f.customer for f in sent], self._shown(kept))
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
            founder_rules=state.brief.rules,
        )

    def _batches(
        self, facts: list[CustomerFacts], brief: CustomerSearchBrief
    ) -> list[list[CustomerFacts]]:
        """One call up to `decide_batch` customers; more are split evenly into
        two calls that run at the same time. With rules to answer, the answers
        are longer, so fewer fit one call."""
        policy = self._policy
        most = policy.decide_batch_with_rules if brief.rules else policy.decide_batch
        if len(facts) <= most:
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
        system = prompt.system_prompt(self._policy, with_rules=bool(state.brief.rules))
        data, sent = prompt.source_data(
            state.brief,
            state.competitors or known_competitors(state.brief),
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

    @staticmethod
    def _urls(numbered: dict[int, FoundCustomer]) -> dict[int, str]:
        return {number: c.url for number, c in numbered.items() if c.url}

    def _domains(self, numbered: dict[int, FoundCustomer]) -> dict[int, str]:
        """Every company and place with its own website, when people are on."""
        if self._people is None or not self._people.available:
            return {}
        return {
            number: domain
            for number, c in numbered.items()
            if c.kind in ("company", "place") and (domain := domain_of(c.url))
        }

    async def _read(
        self,
        numbered: dict[int, FoundCustomer],
        on_read: OnSite | None = None,
        windows: int = 1,
    ) -> dict[int, list[PageText]]:
        if self._sites is None:
            return {}
        return await self._sites.read_all(
            self._urls(numbered),
            seconds=self._policy.research_seconds * windows,
            on_read=on_read,
        )

    async def _read_people(
        self,
        numbered: dict[int, FoundCustomer],
        on_read: OnCompany | None = None,
        windows: int = 1,
    ) -> dict[int, CompanyStaff]:
        """Nothing here fails the search."""
        if self._people is None or not self._people.available:
            return {}
        return await self._people.read_all(
            self._domains(numbered),
            seconds=self._policy.people_seconds * windows,
            on_read=on_read,
        )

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
