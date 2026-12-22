"""The web search pool: providers tried in order, the next one used when one is
down, over its daily cap or returns too little; results merged, repeats dropped."""

from __future__ import annotations

from app.domain.olostep import OlostepUnavailable, SearchHit
from app.services.web_search import SearchPool


class _Provider:
    def __init__(self, *urls: str, down: bool = False) -> None:
        self.urls, self.down = urls, down
        self.queries: list[str] = []

    async def search(self, query: str) -> list[SearchHit]:
        self.queries.append(query)
        if self.down:
            raise OlostepUnavailable("503")
        return [SearchHit(url=u, title=u) for u in self.urls]


class _Redis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, seconds: int) -> None:
        return None


def _pool(*providers: tuple[str, _Provider], redis: _Redis | None = None, cap: int = 0):
    return SearchPool(list(providers), redis or _Redis(), daily_cap=cap)


def _urls(*n: int) -> tuple[str, ...]:
    return tuple(f"https://x.example/{i}" for i in n)


async def test_enough_from_the_first_provider_asks_no_other():
    first, second = _Provider(*_urls(1, 2, 3, 4, 5)), _Provider(*_urls(9))

    found = await _pool(("a", first), ("b", second)).search("robots")

    assert [h.url for h in found.hits] == list(_urls(1, 2, 3, 4, 5))
    assert found.used == ["a"] and second.queries == []


async def test_too_few_results_are_topped_up_without_repeats():
    first, second = _Provider(*_urls(1, 2)), _Provider(*_urls(2, 3))

    found = await _pool(("a", first), ("b", second)).search("robots")

    assert [h.url for h in found.hits] == list(_urls(1, 2, 3))
    assert found.used == ["a", "b"] and found.failed == []


async def test_a_provider_that_is_down_is_passed_over():
    found = await _pool(("a", _Provider(down=True)), ("b", _Provider(*_urls(1)))).search("q")

    assert [h.url for h in found.hits] == list(_urls(1))
    assert found.failed == ["a"] and found.used == ["b"]


async def test_a_provider_over_its_daily_cap_is_not_asked():
    redis = _Redis()
    first, second = _Provider(*_urls(1)), _Provider(*_urls(2))
    pool = _pool(("a", first), ("b", second), redis=redis, cap=1)

    await pool.search("one")
    found = await pool.search("two")

    assert first.queries == ["one"]
    assert found.used == [] and found.hits == [] and second.queries == ["one"]


async def test_no_provider_at_all_is_reported():
    found = await _pool().search("q")

    assert found.hits == [] and found.used == [] and found.failed == []


async def test_with_a_cap_set_a_broken_counter_means_no_search():
    class Broken:
        async def incr(self, key: str) -> int:
            raise ConnectionError("down")

    first = _Provider(*_urls(1))

    found = await SearchPool([("a", first)], Broken(), daily_cap=10).search("q")
    unconfigured = await SearchPool([("a", first)], None, daily_cap=10).search("q")

    assert found.hits == [] and unconfigured.hits == [] and first.queries == []
    assert (await SearchPool([("a", first)], None, daily_cap=0).search("q")).hits
