"""The shared pool of web search and page-reading providers. Every journey and
job gets its search and page reads from here (`open_web`), so the providers,
their keys and the switching between them live in one place. What a journey
searches for, how many results it reads and how it parses them stay in the
journey.

One call: the providers able to do it (search or read) are tried in the
configured order. Within a provider its keys are tried in order: a key out of
credits is set aside until the next UTC day, a refused key for a day, and the
next key is used at once. A provider that is down, refused by its gate or out
of keys passes the call to the next provider. A spent run budget stops at
once; a page no provider can read is that page's problem, not the pool's.
With WEB_FALLBACK_ON_NO_RESULT on, a page one provider cannot read, or a search
it finds nothing for, is put to one more provider before that answer stands.

Each provider keeps its own breaker, pacing and daily cap (olostep_gate.py)
and the run's one WebCallBudget counts calls on every provider."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar

from app.core.olostep_gate import OlostepGate, provider_gate
from app.core.settings import settings, web_provider_keys
from app.core.web_keys import WebKeyState
from app.domain.web_provider import (
    SearchHit,
    WebAuthError,
    WebBudgetExceeded,
    WebCallBudget,
    WebError,
    WebOutOfCredits,
    WebRejected,
    WebUnavailable,
    key_id,
)
from app.net.firecrawl import FirecrawlClient
from app.net.keenable import KeenableClient
from app.net.olostep import OlostepClient
from app.net.tavily import TavilyClient
from app.net.tinyfish import TinyFishClient

logger = logging.getLogger(__name__)

T = TypeVar("T")
Action = Literal["search", "read"]


class WebClient(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...
    async def scrape(self, url: str) -> str: ...
    async def aclose(self) -> None: ...


class ClientFactory(Protocol):
    def __call__(
        self, *, api_key: str, budget: WebCallBudget, gate: Any, max_attempts: int
    ) -> WebClient: ...


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    can_search: bool
    can_read: bool
    build: ClientFactory


def _olostep(*, api_key: str, budget: WebCallBudget, gate: Any, max_attempts: int) -> WebClient:
    return OlostepClient(
        api_key=api_key,
        base_url=settings.olostep_base_url,
        budget=budget,
        timeout_seconds=settings.olostep_timeout_seconds,
        gate=gate,
        max_attempts=max_attempts,
    )


def _firecrawl(*, api_key: str, budget: WebCallBudget, gate: Any, max_attempts: int) -> WebClient:
    return FirecrawlClient(
        api_key=api_key,
        base_url=settings.firecrawl_base_url,
        budget=budget,
        timeout_seconds=settings.olostep_timeout_seconds,
        gate=gate,
        max_attempts=max_attempts,
    )


def _tavily(*, api_key: str, budget: WebCallBudget, gate: Any, max_attempts: int) -> WebClient:
    return TavilyClient(
        api_key=api_key,
        base_url=settings.tavily_base_url,
        budget=budget,
        timeout_seconds=settings.olostep_timeout_seconds,
        gate=gate,
        max_attempts=max_attempts,
    )


def _tinyfish(*, api_key: str, budget: WebCallBudget, gate: Any, max_attempts: int) -> WebClient:
    return TinyFishClient(
        api_key=api_key,
        search_url=settings.tinyfish_search_url,
        fetch_url=settings.tinyfish_fetch_url,
        budget=budget,
        timeout_seconds=settings.olostep_timeout_seconds,
        gate=gate,
        max_attempts=max_attempts,
    )


def _keenable(*, api_key: str, budget: WebCallBudget, gate: Any, max_attempts: int) -> WebClient:
    return KeenableClient(
        api_key=api_key,
        base_url=settings.keenable_base_url,
        budget=budget,
        timeout_seconds=settings.olostep_timeout_seconds,
        gate=gate,
        max_attempts=max_attempts,
    )


# Every provider the pool knows. Adding one is a client in app/net/ and a line here.
PROVIDERS: dict[str, ProviderSpec] = {
    "olostep": ProviderSpec("olostep", can_search=True, can_read=True, build=_olostep),
    "firecrawl": ProviderSpec("firecrawl", can_search=True, can_read=True, build=_firecrawl),
    "tavily": ProviderSpec("tavily", can_search=True, can_read=False, build=_tavily),
    "tinyfish": ProviderSpec("tinyfish", can_search=True, can_read=True, build=_tinyfish),
    "keenable": ProviderSpec("keenable", can_search=True, can_read=True, build=_keenable),
}


@dataclass
class _Provider:
    spec: ProviderSpec
    keys: list[str]
    gate: Any = None
    aside: set[str] = field(default_factory=set)
    checked: bool = False


class _Shared:
    """State every view of one pool shares: clients, set-aside keys, counts."""

    def __init__(
        self,
        providers: Sequence[_Provider],
        *,
        budget: WebCallBudget,
        key_state: WebKeyState,
        max_attempts: int,
    ) -> None:
        self.providers = {p.spec.name: p for p in providers}
        self.budget = budget
        self.key_state = key_state
        self.max_attempts = max_attempts
        self.clients: dict[tuple[str, str], WebClient] = {}
        self.answered: dict[str, int] = {}

    async def usable(self, provider: _Provider) -> list[tuple[str, str]]:
        ids = [(key_id(key), key) for key in provider.keys]
        if not provider.checked:
            provider.checked = True
            reasons = await self.key_state.reasons(provider.spec.name, [kid for kid, _ in ids])
            provider.aside |= {kid for kid, reason in reasons.items() if reason}
        return [(kid, key) for kid, key in ids if kid not in provider.aside]

    def client(self, provider: _Provider, kid: str, key: str) -> WebClient:
        slot = (provider.spec.name, kid)
        if slot not in self.clients:
            self.clients[slot] = provider.spec.build(
                api_key=key, budget=self.budget, gate=provider.gate, max_attempts=self.max_attempts
            )
        return self.clients[slot]

    async def set_aside(
        self, provider: _Provider, kid: str, reason: Literal["empty", "refused"]
    ) -> None:
        provider.aside.add(kid)
        logger.warning(
            "web.key_set_aside",
            extra={"extra_fields": {"provider": provider.spec.name, "key": kid, "reason": reason}},
        )
        await self.key_state.mark(provider.spec.name, kid, reason)

    async def count(self, name: str) -> None:
        self.answered[name] = self.answered.get(name, 0) + 1
        await self.key_state.count_answer(name)


class WebAccess:
    """Has the same `search` and `scrape` as one provider's client, so every
    journey's own search and page-read code takes it unchanged."""

    def __init__(self, shared: _Shared, *, search: Sequence[str], read: Sequence[str]) -> None:
        self._shared = shared
        self.search_providers = list(search)
        self.read_providers = list(read)

    @property
    def budget(self) -> WebCallBudget:
        return self._shared.budget

    @property
    def answered(self) -> dict[str, int]:
        """Calls each provider answered in this run, for usage logs."""
        return dict(self._shared.answered)

    def only(self, name: str) -> WebAccess:
        """This pool limited to one provider, keys still switching. For callers
        that merge providers' results themselves (the agents' web search)."""
        return WebAccess(
            self._shared,
            search=[n for n in self.search_providers if n == name],
            read=[n for n in self.read_providers if n == name],
        )

    async def search(self, query: str) -> list[SearchHit]:
        return await self._call("search", lambda client: client.search(query))

    async def scrape(self, url: str) -> str:
        """Rendered markdown of `url`."""
        return await self._call("read", lambda client: client.scrape(url))

    async def aclose(self) -> None:
        clients = list(self._shared.clients.values())
        self._shared.clients.clear()
        for client in clients:
            await client.aclose()

    async def _call(self, action: Action, op: Callable[[WebClient], Awaitable[T]]) -> T:
        names = self.search_providers if action == "search" else self.read_providers
        last: WebError = WebUnavailable("no_usable_key")
        # The first "nothing here" answer, kept while one more provider is asked.
        refused: WebRejected | None = None
        nothing: list[T] = []
        no_results = 0
        for name in names:
            if no_results == 2:
                break

            provider = self._shared.providers[name]
            for kid, key in await self._shared.usable(provider):
                client = self._shared.client(provider, kid, key)
                try:
                    result = await op(client)
                except WebBudgetExceeded:
                    if not no_results:
                        raise
                    no_results = 2  # no call left for a second try
                    break
                except WebOutOfCredits as exc:
                    await self._shared.set_aside(provider, kid, "empty")
                    last = exc
                    continue
                except WebAuthError as exc:
                    await self._shared.set_aside(provider, kid, "refused")
                    last = exc
                    continue
                except WebRejected as exc:
                    if action == "read":
                        if not settings.web_fallback_on_no_result:
                            raise
                        refused = refused or exc
                        no_results += 1
                    last = exc
                    break
                except WebUnavailable as exc:
                    last = exc
                    break
                await self._shared.count(name)
                if result == [] and settings.web_fallback_on_no_result:
                    nothing.append(result)
                    no_results += 1
                    break
                return result
        if nothing:
            return nothing[0]
        raise refused or last


def configured_providers() -> list[str]:
    """Providers in the configured orders that have at least one key."""
    names = dict.fromkeys([*settings.web_search_providers, *settings.web_read_providers])
    return [name for name in names if name in PROVIDERS and web_provider_keys(name)]


def web_configured() -> bool:
    return bool(configured_providers())


def open_web(
    redis: Any,
    budget: WebCallBudget,
    *,
    max_attempts: int = 2,
    wrap_gate: Callable[[OlostepGate], Any] | None = None,
) -> WebAccess | None:
    """The pool for one run or request, or None when no provider has a key.
    `wrap_gate` adjusts each provider's shared gate for this caller (the
    founder journey's site reads never count a broken site as an outage)."""
    names = configured_providers()
    if not names:
        return None
    providers = []
    for name in names:
        gate = provider_gate(redis, name)
        if gate is not None and wrap_gate is not None:
            gate = wrap_gate(gate)
        providers.append(_Provider(PROVIDERS[name], web_provider_keys(name), gate))
    shared = _Shared(
        providers, budget=budget, key_state=WebKeyState(redis), max_attempts=max_attempts
    )
    return WebAccess(
        shared,
        search=[n for n in settings.web_search_providers if n in names and PROVIDERS[n].can_search],
        read=[n for n in settings.web_read_providers if n in names and PROVIDERS[n].can_read],
    )


@dataclass(frozen=True)
class ProviderStatus:
    name: str
    can_search: bool
    can_read: bool
    in_search_order: bool
    in_read_order: bool
    keys: int
    keys_out_of_credits: int
    keys_refused: int
    breaker_open: bool | None
    answered_today: int


async def provider_history(redis: Any) -> list[dict[str, Any]]:
    """Calls each provider answered per UTC day, for the admin usage charts."""
    found = await WebKeyState(redis).answered_by_day(list(PROVIDERS))
    return [{"day": day, "name": name, "answered": n} for day, name, n in found]


async def provider_status(redis: Any) -> list[ProviderStatus]:
    """What the pool can use right now, for the admin view. Counts and states
    only: never a key, never a key id."""
    state = WebKeyState(redis)
    out: list[ProviderStatus] = []
    for name, spec in PROVIDERS.items():
        kids = [key_id(key) for key in web_provider_keys(name)]
        reasons = await state.reasons(name, kids)
        gate = provider_gate(redis, name)
        out.append(
            ProviderStatus(
                name=name,
                can_search=spec.can_search,
                can_read=spec.can_read,
                in_search_order=name in settings.web_search_providers,
                in_read_order=name in settings.web_read_providers,
                keys=len(kids),
                keys_out_of_credits=sum(1 for r in reasons.values() if r == "empty"),
                keys_refused=sum(1 for r in reasons.values() if r == "refused"),
                breaker_open=await gate.is_open() if gate is not None else None,
                answered_today=await state.answered_today(name),
            )
        )
    return out
