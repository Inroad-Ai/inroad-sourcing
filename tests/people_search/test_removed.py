"""People who asked to be removed are never shown: not in the final answer,
not in the early one, not from GitHub. The same suppression ledger as the
company reads, and nobody unchecked is shown."""

from __future__ import annotations

import logging

import pytest
from pydantic import SecretStr

from app.core.settings import settings
from app.domain.people_keys import name_key, name_key_form
from app.domain.people_suppression import SuppressionKind, SuppressionSet, write_key
from app.pipelines.people_search.core import partial
from app.pipelines.people_search.jobs import find_people as job
from app.pipelines.people_search.schemas.search import FoundPerson, PersonSource
from app.services import people_api
from app.services.people_config import load_keyring
from tests.people_helpers import TEST_KEY_V1, b64
from tests.people_search.fakes import PEOPLE, OlostepFake
from tests.people_search.test_job import _pending, _Redis, sessions, use  # noqa: F401

pytestmark = pytest.mark.asyncio

KEYS = f"1:active:{b64(TEST_KEY_V1)}"


@pytest.fixture
def ledger(monkeypatch):
    found = {"set": SuppressionSet()}

    async def versions_in_use(db):
        return {1}

    async def load_matches(db, keys):
        return found["set"]

    monkeypatch.setattr(settings, "people_suppression_keys", SecretStr(KEYS))
    monkeypatch.setattr(people_api.ledger, "versions_in_use", versions_in_use)
    monkeypatch.setattr(people_api.ledger, "load_matches", load_matches)
    return found


def _ledger_of(kind: SuppressionKind, fields: tuple[str, ...]) -> SuppressionSet:
    key = write_key(kind, fields, load_keyring(settings))
    return SuppressionSet(macs=frozenset({(key.kind, key.key_version, key.key_hmac)}))


async def _run(sessions, monkeypatch, redis=None):  # noqa: F811
    use(monkeypatch, OlostepFake(), {"people": [p | {"page": 2} for p in PEOPLE]})
    search = await _pending(sessions)
    await job.find_people({"redis": redis} if redis else {}, str(search.id))
    await sessions.refresh(search)
    return search


@pytest.mark.parametrize(
    "kind,fields",
    [
        (SuppressionKind.PERSON_ANY_DOMAIN, (name_key_form("Bilal Ahmed"),)),
        # Held under the domain of the company the page gives them.
        (SuppressionKind.PERSON, ("payfast.pk", name_key("Ayesha Khan"))),
    ],
)
async def test_a_removed_person_is_in_no_answer(
    sessions,  # noqa: F811
    ledger,
    monkeypatch,
    caplog,
    kind,
    fields,  # noqa: F811
):
    ledger["set"] = _ledger_of(kind, fields)
    gone, kept = (
        ("Bilal Ahmed", "Ayesha Khan")
        if kind is SuppressionKind.PERSON_ANY_DOMAIN
        else ("Ayesha Khan", "Bilal Ahmed")
    )
    shown: list[list[str]] = []

    async def write(redis, search_id, people: list[FoundPerson]):
        shown.append([p.name for p in people])

    monkeypatch.setattr(partial, "write", write)
    caplog.set_level(logging.DEBUG)

    search = await _run(sessions, monkeypatch, _Redis())

    assert [p["name"] for p in search.result["people"]] == [kept]
    assert search.result["removed"]["removed"] == 1
    assert shown and all(gone not in names for names in shown)
    assert gone not in caplog.text
    assert all(gone not in str(r.__dict__) for r in caplog.records)


async def test_when_the_check_cannot_be_done_nobody_is_shown(sessions, ledger, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "people_suppression_keys", None)

    search = await _run(sessions, monkeypatch)

    assert search.status == "completed" and search.result["people"] == []


async def test_a_removed_github_developer_is_dropped(sessions, ledger):  # noqa: F811
    ledger["set"] = _ledger_of(SuppressionKind.PERSON_ANY_DOMAIN, (name_key_form("Ada Volt"),))
    from app.pipelines.people_search.core.policy import PeopleSearchPolicy
    from app.pipelines.people_search.core.state import SearchState
    from app.pipelines.people_search.steps.gates.stage import GatesStage
    from tests.people_search.fakes import brief

    def developer(name: str) -> FoundPerson:
        url = f"https://github.com/{name.split()[0].lower()}"
        source = PersonSource(url=url, kind="github", quote=f"{name}.")
        return FoundPerson(name=name, sources=[source], found_by=["github"])

    state = SearchState(brief=brief(), people=[developer("Ada Volt"), developer("Cy Kept")])
    stage = GatesStage(PeopleSearchPolicy(), job._unsuppressed)

    assert [p.name for p in await stage.preview(state)] == ["Cy Kept"]
    await stage.run(state)

    assert [p.name for p in state.people] == ["Cy Kept"]
    assert state.removed["removed"] == 1
