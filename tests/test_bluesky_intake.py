"""Bluesky Jetstream: the pure parser and the batch service over a fake
connection (no socket is ever opened)."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.domain.register_discovery import RegisterEntry
from app.services import bluesky_intake
from app.signals import bluesky


def _msg(text: str, time_us: int = 1, *, uri: str | None = None, kind="commit", op="create") -> str:
    record: dict = {"text": text, "createdAt": "2026-11-28T10:00:00Z"}
    if uri:
        record["facets"] = [{"features": [{"$type": "x#link", "uri": uri}]}]
    return json.dumps(
        {
            "did": "did:plc:abc",
            "time_us": time_us,
            "kind": kind,
            "commit": {"operation": op, "collection": "app.bsky.feed.post", "record": record},
        }
    )


def test_parse_event_keeps_text_links_and_drops_the_author():
    event = bluesky.parse_event(
        _msg("We're hiring! https://acme.dev/jobs.", 7, uri="https://x.io/a")
    )
    assert event.time_us == 7
    assert event.links == ("https://acme.dev/jobs", "https://x.io/a")
    assert not hasattr(event, "did")


@pytest.mark.parametrize(
    "data",
    [b"nope", "{}", _msg("hi", kind="identity"), _msg("hi", op="delete"), _msg("   ")],
)
def test_parse_event_ignores_other_and_malformed(data):
    assert bluesky.parse_event(data) is None


def test_hiring_classifier_and_hosts():
    assert bluesky.is_hiring_post("Hiring for our FIRST ENGINEER")
    assert not bluesky.is_hiring_post("lunch was good")
    assert bluesky.company_host("https://www.acme.dev/jobs") == "acme.dev"
    assert bluesky.company_host("https://bsky.app/profile/x") is None
    assert bluesky.company_host("https://jobs.linkedin.com/x") is None


class _Conn:
    def __init__(self, messages, hang=False):
        self._messages, self._hang = messages, hang

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for m in self._messages:
            yield m
        if self._hang:
            await asyncio.sleep(60)


class _Store:
    def __init__(self):
        self.entries: list[RegisterEntry] = []

    async def __call__(self, entries):
        self.entries += entries
        return len(entries)


@pytest.mark.asyncio
async def test_service_stores_company_hosts_and_returns_the_cursor():
    urls: list[str] = []
    messages = [
        _msg("We're hiring https://acme.dev/jobs", 10),
        _msg("we are hiring https://acme.dev/about", 11),
        _msg("nice day https://other.com", 12),
        _msg("join our team https://bsky.app/x", 13),
    ]

    def connect(url):
        urls.append(url)
        return _Conn(messages)

    store = _Store()
    outcome = await bluesky_intake.run(cursor=5, store=store, connect=connect)
    assert "cursor=5" in urls[0] and "wantedCollections=app.bsky.feed.post" in urls[0]
    assert outcome.cursor == 13 and outcome.events == 4 and outcome.hiring == 3
    assert [e.external_id for e in store.entries] == ["acme.dev"]
    assert store.entries[0].raw_data == {"domain": "acme.dev"}


@pytest.mark.asyncio
async def test_service_stops_at_the_time_budget_and_keeps_progress():
    store = _Store()
    outcome = await bluesky_intake.run(
        cursor=None,
        store=store,
        connect=lambda url: _Conn([_msg("we're hiring https://a.dev", 3)], hang=True),
        max_seconds=0.2,
    )
    assert outcome.cursor == 3 and [e.external_id for e in store.entries] == ["a.dev"]


@pytest.mark.asyncio
async def test_service_stops_at_the_event_cap(monkeypatch):
    monkeypatch.setattr(bluesky_intake, "MAX_EVENTS", 2)
    outcome = await bluesky_intake.run(
        cursor=None,
        store=_Store(),
        connect=lambda url: _Conn([_msg("a", i) for i in range(1, 9)]),
    )
    assert outcome.events == 2 and outcome.cursor == 2
