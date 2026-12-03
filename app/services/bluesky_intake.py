"""Bluesky Jetstream intake, one short batch per run: connects from the saved
cursor, reads up to MAX_EVENTS posts or MAX_SECONDS, and keeps the company
sites named in hiring posts as register leads. Post text and authors are
never stored. This is the only module that opens a WebSocket, and only to
the fixed Jetstream host."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from websockets.asyncio.client import connect as ws_connect

from app.domain.register_discovery import RegisterEntry, RegisterSource, company_host
from app.services.register_intake import Store
from app.signals import bluesky

logger = logging.getLogger(__name__)

MAX_EVENTS = 1000
MAX_SECONDS = 120.0
MAX_MESSAGE_BYTES = 64 * 1024

Connect = Callable[[str], AbstractAsyncContextManager[Any]]


def _connect(url: str) -> AbstractAsyncContextManager[Any]:
    return ws_connect(url, max_size=MAX_MESSAGE_BYTES, open_timeout=15)


@dataclass(frozen=True)
class BlueskyOutcome:
    cursor: int | None
    events: int = 0
    hiring: int = 0
    stored: int = 0


def stream_url(cursor: int | None) -> str:
    params: dict[str, Any] = {"wantedCollections": bluesky.POST_COLLECTION}
    if cursor is not None:
        params["cursor"] = cursor
    return f"{bluesky.JETSTREAM_URL}?{urlencode(params)}"


def to_entry(host: str) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.BLUESKY,
        external_id=host,
        company_name=host,
        country="unknown",
        industry_hint="hiring post",
        raw_data={"domain": host},
    )


async def _read(connection: Any, found: dict[str, RegisterEntry], state: dict[str, Any]) -> None:
    async for message in connection:
        event = bluesky.parse_event(message)
        if event is None:
            continue
        state["events"] += 1
        state["cursor"] = event.time_us
        if bluesky.is_hiring_post(event.text):
            state["hiring"] += 1
            for link in event.links:
                host = company_host(link)
                if host:
                    found.setdefault(host, to_entry(host))
        if state["events"] >= MAX_EVENTS:
            return


async def run(
    *,
    cursor: int | None,
    store: Store,
    connect: Connect = _connect,
    max_seconds: float = MAX_SECONDS,
) -> BlueskyOutcome:
    found: dict[str, RegisterEntry] = {}
    state: dict[str, Any] = {"events": 0, "hiring": 0, "cursor": cursor}
    try:
        async with connect(stream_url(cursor)) as connection:
            await asyncio.wait_for(_read(connection, found, state), timeout=max_seconds)
    except TimeoutError:
        pass  # the time budget is the normal way a batch ends
    stored = await store(list(found.values())) if found else 0
    return BlueskyOutcome(
        cursor=state["cursor"], events=state["events"], hiring=state["hiring"], stored=stored
    )
