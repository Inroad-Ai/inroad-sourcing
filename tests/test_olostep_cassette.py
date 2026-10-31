import json

import pytest

from app.domain.olostep import OlostepBudgetExceeded, OlostepCallBudget, OlostepError, SearchHit
from scripts.olostep_cassette import Cassette, client_factory

HITS = [SearchHit("https://boards.greenhouse.io/acme/jobs/1", "Backend Engineer at Acme", None)]


class LiveOlostep:
    def __init__(self, *, budget: OlostepCallBudget, **_):
        self.budget = budget
        self.closed = False

    async def search(self, query):
        self.budget.reserve()
        return HITS

    async def scrape(self, url):
        self.budget.reserve()
        return f"page {url}"

    async def aclose(self):
        self.closed = True


async def test_record_then_replay_gives_the_same_answers_and_spends_the_same_budget(tmp_path):
    path = tmp_path / "cassette.json"
    recording = client_factory(Cassette(path, "record"), LiveOlostep)(budget=OlostepCallBudget(5))
    assert await recording.search('"Backend Engineer"') == HITS
    assert await recording.scrape("https://acme.com/team") == "page https://acme.com/team"
    await recording.aclose()

    budget = OlostepCallBudget(5)
    replay = client_factory(Cassette(path, "replay"), _never_called)(budget=budget)
    assert await replay.search('"Backend Engineer"') == HITS
    assert await replay.scrape("https://acme.com/team") == "page https://acme.com/team"
    assert budget.calls == 2


async def test_a_replay_miss_fails_like_an_outage_and_is_counted(tmp_path):
    path = tmp_path / "cassette.json"
    path.write_text(json.dumps({"search": {}, "scrape": {}}))
    replay = client_factory(Cassette(path, "replay"), _never_called)(budget=OlostepCallBudget(5))

    with pytest.raises(OlostepError):
        await replay.search('"Data Analyst"')
    assert json.loads(path.read_text())["misses"] == {'search:"Data Analyst"': 1}


async def test_replay_respects_the_run_budget(tmp_path):
    path = tmp_path / "cassette.json"
    path.write_text(json.dumps({"search": {"q": []}}))
    replay = client_factory(Cassette(path, "replay"), _never_called)(budget=OlostepCallBudget(1))
    await replay.search("q")
    with pytest.raises(OlostepBudgetExceeded):
        await replay.search("q")


async def test_a_recording_stops_at_its_live_call_ceiling_across_restarts(tmp_path):
    path = tmp_path / "cassette.json"
    first = client_factory(Cassette(path, "record", max_live=2), LiveOlostep)
    await first(budget=OlostepCallBudget(5)).search("a")
    restarted = client_factory(Cassette(path, "record", max_live=2), LiveOlostep)
    client = restarted(budget=OlostepCallBudget(5))
    await client.search("b")
    with pytest.raises(OlostepBudgetExceeded):
        await client.search("c")
    assert json.loads(path.read_text())["live_calls"] == 2


async def test_extend_replays_what_it_has_and_records_the_rest(tmp_path):
    path = tmp_path / "cassette.json"
    path.write_text(json.dumps({"search": {"known": []}, "live_calls": 0}))
    live = []

    class Counting(LiveOlostep):
        async def search(self, query):
            live.append(query)
            return await super().search(query)

    budget = OlostepCallBudget(5)
    client = client_factory(Cassette(path, "extend", max_live=5), Counting)(budget=budget)
    assert await client.search("known") == []
    assert await client.search("new") == HITS
    assert live == ["new"] and budget.calls == 2
    assert json.loads(path.read_text())["live_calls"] == 1


def test_replay_needs_a_recorded_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        Cassette(tmp_path / "missing.json", "replay")


def _never_called(**_):
    raise AssertionError("replay must not build a live client")
