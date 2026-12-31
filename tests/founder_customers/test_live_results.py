"""While a search runs, the customers it has already checked are shown: the
best few are decided first while the rest are read, kept in Redis per attempt,
and returned by the status read until the final list replaces them. Showing
them never fails a search."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from app.domain.llm import LLMStructuredResult
from app.pipelines.founder_customers.core import live
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer, Proof
from app.pipelines.founder_customers.schemas.verdicts import Verdict, Verdicts
from app.pipelines.founder_customers.steps.research.stage import ResearchStage
from tests.founder_customers.test_research import FakeSites, brief, customer, page
from tests.founder_customers.test_search import AddsCompetitor, sessions  # noqa: F401
from tests.founder_customers.test_search import brief as search_brief
from tests.test_research_ownership import pool  # noqa: F401

POLICY = CustomerSearchPolicy()
_NUMBER = re.compile(r"^CUSTOMER (\d+) ", re.MULTILINE)
_NAME = re.compile(r"^CUSTOMER (\d+) \| [^|]+\| [^|]+\| ([^|]+?) \|", re.MULTILINE)


class Judge:
    """Keeps every customer it is shown, except the names it is told to remove."""

    def __init__(self, remove: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.remove = remove
        self.asked: list[list[int]] = []

    async def generate_structured(self, *, system_prompt, source_data, schema):
        numbers = [int(n) for n in _NUMBER.findall(source_data)]
        self.asked.append(numbers)
        names = dict(_NAME.findall(source_data))
        verdicts = [
            Verdict(number=n, keep=names.get(str(n)) not in self.remove, reason="not_a_fit")
            for n in numbers
        ]
        return LLMStructuredResult(Verdicts(customers=verdicts), "fake", "fake", 1, 1, 1)


class Shown:
    def __init__(self) -> None:
        self.lists: list[list[FoundCustomer]] = []

    async def __call__(self, customers: list[FoundCustomer]) -> None:
        self.lists.append(customers)


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def rpush(self, key: str, value: str) -> None:
        self.lists.setdefault(key, []).append(value)

    async def expire(self, key: str, seconds: int) -> None:
        return None

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        return self.lists.get(key, [])


def many(count: int) -> list[FoundCustomer]:
    return [customer(f"Company{i}", i) for i in range(1, count + 1)]


async def research(customers, model, policy=POLICY, sites=None) -> tuple[SearchState, Shown]:
    shown = Shown()
    state = SearchState(brief=brief("giants"), customers=list(customers), preview=shown)
    await ResearchStage(sites or FakeSites({}), model, policy).run(state)
    return state, shown


# --- the first wave -------------------------------------------------------------------------


async def test_the_best_few_are_decided_and_shown_before_the_rest():
    customers = many(12)
    sites = FakeSites({c.url: page("We run Docker.", c.url) for c in customers})
    judge = Judge(remove={"Company2"})

    state, shown = await research(customers, judge, sites=sites)

    assert judge.asked == [list(range(1, 9)), list(range(9, 13))]
    assert len(sites.calls) == 1 and len(sites.calls[0]) == 12
    [early] = shown.lists
    assert [c.name for c in early] == [f"Company{i}" for i in (1, 3, 4, 5, 6, 7, 8)]
    assert [c.rank for c in early] == list(range(1, 8))
    # The final list is every wave, decided together, as before.
    assert [c.name for c in state.customers] == [f"Company{i}" for i in range(1, 13) if i != 2]
    assert dict(state.removed) == {"not_a_fit": 1}
    assert state.usage["customers_checked"] == 12


async def test_a_short_list_is_one_wave_and_shows_nothing_early():
    judge = Judge()
    state, shown = await research(many(POLICY.first_wave), judge)

    assert judge.asked == [list(range(1, POLICY.first_wave + 1))]
    assert shown.lists == [] and len(state.customers) == POLICY.first_wave


async def test_no_first_wave_when_the_rest_would_need_two_calls():
    policy = CustomerSearchPolicy(decide_batch=10, max_customers_per_kind=100)
    judge = Judge()

    _, shown = await research(many(policy.first_wave + 11), judge, policy=policy)

    assert len(judge.asked) == 2 and shown.lists == []
    assert judge.asked[0][0] == 1 and len(judge.asked[0]) == 10


async def test_a_first_wave_with_nothing_kept_shows_nothing():
    judge = Judge(remove={f"Company{i}" for i in range(1, 9)})
    state, shown = await research(many(10), judge)

    assert shown.lists == []
    assert [c.name for c in state.customers] == ["Company9", "Company10"]


async def test_customers_shown_early_drop_name_only_proof_as_the_final_list_does():
    customers = many(12)
    logo = Proof(quote="Company1 logo", url="https://rival.example/customers")
    real = Proof(quote="Hiring a Docker engineer", url="https://jobs.example/1")
    customers[0] = customers[0].model_copy(update={"proof": [logo, real]})

    state, shown = await research(customers, Judge())

    [early] = shown.lists
    assert [p.quote for p in early[0].proof] == ["Hiring a Docker engineer"]
    assert [p.quote for p in state.customers[0].proof] == ["Hiring a Docker engineer"]


# --- slow sites do not hold up the first wave -----------------------------------------------


class SlowSites(FakeSites):
    """Reads every site at once, except the slow ones, which wait for `release`."""

    def __init__(self, customers, slow: set[int]) -> None:
        super().__init__({c.url: page("We run Docker.", c.url) for c in customers})
        self.slow = slow
        self.release = asyncio.Event()

    async def read_all(self, urls, *, seconds, on_read=None):
        self.calls.append(list(urls.values()))
        found = {n: [self.pages[url]] for n, url in urls.items()}
        for number in urls:
            if number not in self.slow:
                on_read(number, found[number])
        await self.release.wait()
        for number in self.slow:
            on_read(number, found[number])
        return found


class ReleasingJudge(Judge):
    """Lets the slow sites finish once it has been asked about the first wave."""

    def __init__(self, sites: SlowSites) -> None:
        super().__init__()
        self.sites = sites
        self.blocks: list[str] = []

    async def generate_structured(self, *, system_prompt, source_data, schema):
        self.blocks.append(source_data)
        self.sites.release.set()
        return await super().generate_structured(
            system_prompt=system_prompt, source_data=source_data, schema=schema
        )


async def test_a_slow_site_moves_to_the_later_wave_and_is_still_read():
    customers = many(12)
    sites = SlowSites(customers, slow={2})
    judge = ReleasingJudge(sites)
    policy = CustomerSearchPolicy(first_wave_read_seconds=0.01)

    state, shown = await research(customers, judge, policy=policy, sites=sites)

    # The next best customer that was ready takes the slow one's place.
    assert judge.asked == [[1, 3, 4, 5, 6, 7, 8, 9], [2, 10, 11, 12]]
    assert "PAGE: not read" not in judge.blocks[1]
    [early] = shown.lists
    assert "Company2" not in [c.name for c in early]
    # The final list is in the same order as when every site was quick.
    assert [c.name for c in state.customers] == [f"Company{i}" for i in range(1, 13)]
    assert state.usage["customers_checked"] == 12


async def test_the_first_wave_waits_for_enough_sites_to_be_read():
    customers = many(12)
    sites = SlowSites(customers, slow=set(range(3, 13)))
    judge = ReleasingJudge(sites)
    policy = CustomerSearchPolicy(first_wave_read_seconds=0.01, first_wave_min=3)

    async def release_later() -> None:
        # Only two are ready at the limit, so the wave waits for more.
        await asyncio.sleep(0.05)
        assert judge.asked == []
        sites.release.set()

    (state, _), _ = await asyncio.gather(
        research(customers, judge, policy=policy, sites=sites), release_later()
    )

    assert judge.asked[0] == list(range(1, 9))
    assert len(state.customers) == 12


async def test_the_rest_are_asked_while_the_first_wave_is_still_being_decided():
    customers = many(12)
    second_asked = asyncio.Event()

    class SlowFirstAnswer(Judge):
        async def generate_structured(self, *, system_prompt, source_data, schema):
            if "CUSTOMER 1 " in source_data:
                await asyncio.wait_for(second_asked.wait(), timeout=2)
            else:
                second_asked.set()
            return await super().generate_structured(
                system_prompt=system_prompt, source_data=source_data, schema=schema
            )

    state, shown = await research(customers, SlowFirstAnswer())

    assert len(state.customers) == 12 and len(shown.lists) == 1


async def test_each_wave_is_timed():
    state, _ = await research(many(12), Judge())
    assert [t["stage"] for t in state.timings] == ["first_wave_read", "first_wave"]
    assert all(t["ms"] >= 0 for t in state.timings)


# --- the runner -----------------------------------------------------------------------------


class ShowsOne:
    name = "research"

    async def run(self, state: SearchState) -> None:
        state.customers = [customer("Acme", phone="+1 555 0100")]
        await state.preview(state.customers)


async def test_customers_shown_early_carry_their_way_to_reach_them():
    shown = Shown()
    await CustomerSearchPipeline([ShowsOne()]).run(search_brief(), on_customers=shown)

    [[acme]] = shown.lists
    assert acme.name == "Acme" and acme.contact.route == "phone"


async def test_a_broken_live_store_never_fails_the_search():
    async def broken(customers: list[FoundCustomer]) -> None:
        raise ConnectionError("redis down")

    state = await CustomerSearchPipeline([ShowsOne()]).run(search_brief(), on_customers=broken)
    assert [c.name for c in state.customers] == ["Acme"]


class AddsNothing:
    name = "customers"

    async def run(self, state: SearchState) -> None:
        state.notes.append("nothing new about the market")


async def test_competitors_are_reported_once_as_their_step_ends():
    seen: list[list[str]] = []

    async def remember(competitors, investors) -> None:
        seen.append([c.name for c in competitors])

    await CustomerSearchPipeline([AddsCompetitor(), AddsNothing()]).run(
        search_brief(), on_market=remember
    )
    assert seen == [["KodeKloud"]]


async def test_a_broken_market_store_never_fails_the_search():
    async def broken(competitors, investors) -> None:
        raise ConnectionError("redis down")

    state = await CustomerSearchPipeline([AddsCompetitor()]).run(search_brief(), on_market=broken)
    assert [c.name for c in state.competitors] == ["KodeKloud"]


# --- the store and the status read --------------------------------------------------------------


async def test_the_live_list_is_kept_per_attempt():
    redis = _Redis()
    await live.save(redis, "s-1", 1, [customer("Acme")])

    assert [c.name for c in await live.load(redis, "s-1", 1)] == ["Acme"]
    assert await live.load(redis, "s-1", 2) == []
    assert await live.load(redis, "s-2", 1) == []


async def test_the_status_read_shows_checked_customers_while_running_then_the_final_list(
    sessions,  # noqa: F811
    pool,  # noqa: F811
    monkeypatch,
):
    from app.core.settings import settings
    from app.pipelines.founder_customers.api import service as customer_search_api
    from app.pipelines.founder_customers.jobs import find_customers as job
    from tests.founder_customers.test_search import _pending
    from tests.test_research_ownership import API, as_, client

    redis = _Redis()
    search = await _pending(sessions)
    reads: list[dict[str, Any]] = []

    async def status() -> dict[str, Any]:
        async with client() as c:
            return (await c.get(f"/v1/customer-searches/{search.id}", headers=as_(API))).json()

    class ShowsThenFinishes:
        name = "research"

        async def run(self, state: SearchState) -> None:
            reads.append(await status())
            await state.preview([customer("Acme")])
            reads.append(await status())
            state.customers = [customer("Acme"), customer("Globex", 2)]

    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(
        job,
        "_pipeline",
        lambda redis=None, search_id="": (
            CustomerSearchPipeline([AddsCompetitor(), ShowsThenFinishes()]),
            [],
        ),
    )
    monkeypatch.setattr(customer_search_api, "get_redis_pool", lambda: redis)

    await job.find_customers({"redis": redis}, str(search.id))
    final = await status()
    # The competitor step had ended by the first read, so its finds are there already.
    assert [c["name"] for c in reads[0]["competitors"]] == ["KodeKloud"]

    assert [r["status"] for r in reads] == ["running", "running"]
    assert reads[0]["customers"] == []
    assert [c["name"] for c in reads[1]["customers"]] == ["Acme"]
    assert final["status"] == "completed"
    assert [c["name"] for c in final["customers"]] == ["Acme", "Globex"]


async def test_an_unreadable_live_list_reads_as_empty(sessions, pool, monkeypatch):  # noqa: F811
    from app.pipelines.founder_customers.api import service as customer_search_api
    from tests.founder_customers.test_search import _pending
    from tests.test_research_ownership import API, as_, client

    class Down(_Redis):
        async def get(self, key: str) -> str | None:
            raise ConnectionError("redis down")

    from datetime import timedelta

    from app.pipelines.founder_customers.db import customer_search as search_db

    search = await _pending(sessions)
    await search_db.claim_search(
        sessions, search_id=search.id, ttl=timedelta(minutes=5), max_attempts=2
    )
    monkeypatch.setattr(customer_search_api, "get_redis_pool", lambda: Down())

    async with client() as c:
        read = await c.get(f"/v1/customer-searches/{search.id}", headers=as_(API))

    assert read.status_code == 200
    assert read.json()["status"] == "running" and read.json()["customers"] == []
