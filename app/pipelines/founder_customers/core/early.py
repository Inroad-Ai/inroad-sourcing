"""The early list: what a running search shows before research has decided
anything. As each source answers, up to `early_list_size` of its finds are
shown, marked `checking`, built only from what the source gave: no model call
and no extra request. Research then puts the decided customers first and drops
the ones it rejects. None of this touches the stored result.

A row keeps its place on screen once shown; rows are ordered by the listed
order of their source, never by which answered first. A bug here costs only
the early list, never the search."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Concatenate, ParamSpec

from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer
from app.pipelines.founder_customers.shared.text import domain_of, is_named, name_key
from app.pipelines.founder_customers.steps.companies.leads import (
    OVERTURE,
    Lead,
    merge,
    remove_not_customers,
    to_customer,
)
from app.pipelines.founder_customers.steps.research.rules import with_real_proof

if TYPE_CHECKING:
    from app.pipelines.founder_customers.core.state import SearchState

logger = logging.getLogger(__name__)

# Company sources take their position in the list of sources; places and
# groups come after them.
PLACE_SLOT = 100
GROUP_SLOT = 101

_P = ParamSpec("_P")


@dataclass
class Row:
    order: tuple[int, int]  # (source slot, when it was added)
    customer: FoundCustomer


@dataclass
class EarlyList:
    # Rows wanted; 0 turns the early list off.
    size: int = 0
    rows: list[Row] = field(default_factory=list)
    # What each source has found so far, shown or not.
    leads: dict[int, list[Lead]] = field(default_factory=dict)
    customers: dict[int, list[FoundCustomer]] = field(default_factory=dict)
    # Places and companies of a trade read per city, before the places step
    # ends and before the competitors are known.
    cities: dict[int, tuple[list[FoundCustomer], list[Lead]]] = field(default_factory=dict)
    decided: list[FoundCustomer] = field(default_factory=list)
    # Keys research rejected: never shown again.
    dropped: set[str] = field(default_factory=set)
    published: bool = False
    added: int = 0
    # One list is written at a time, so an older one never lands last.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _keys(customer: FoundCustomer) -> set[str]:
    """What makes two rows the same customer. Many groups share one host, so
    they are told apart by their page, not their site."""
    keys = {f"name:{customer.kind}:{name_key(customer.name) or customer.name.casefold()}"}
    if customer.url:
        shared_host = customer.kind in ("community", "person")
        keys.add(f"url:{customer.url if shared_host else domain_of(customer.url)}")
    return keys


def _guarded(
    action: Callable[Concatenate[SearchState, _P], Awaitable[None]],
) -> Callable[Concatenate[SearchState, _P], Awaitable[None]]:
    @wraps(action)
    async def run(state: SearchState, *args: _P.args, **kwargs: _P.kwargs) -> None:
        if state.early.size <= 0:
            return
        try:
            async with state.early.lock:
                await action(state, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the early list never fails a search
            logger.warning(
                "customer_search.early_list_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )

    return run


def _companies(state: SearchState, leads: Sequence[Lead]) -> list[FoundCustomer]:
    """The source's finds as customers, in its own order, without the ones
    that are clearly not customers."""
    product = state.brief.product
    kept, _ = remove_not_customers(
        merge(leads, max_proofs=1),
        own_domain=domain_of(product.website),
        own_name=product.name,
        competitor_domains=[c.website for c in state.competitors],
        competitor_names=[c.name for c in state.competitors],
        excluded_names=state.brief.exclude.companies,
        known_domains=state.brief.already_found.websites,
        known_names=state.brief.already_found.names,
    )
    return [to_customer(c, 1, max_found_with=1) for c in kept]


def _unwanted_names(state: SearchState) -> set[str]:
    names = [
        state.brief.product.name,
        *(c.name for c in state.competitors),
        *state.brief.exclude.companies,
        *state.brief.already_found.names,
    ]
    return {name_key(n) for n in names} - {""}


def _is_competitor(state: SearchState, customer: FoundCustomer) -> bool:
    """By website or name; a place also by the start of its name, as the places
    step matches it."""
    key = name_key(customer.name)
    names = {name_key(c.name) for c in state.competitors} - {""}
    if customer.kind == "place":
        return is_named(key, names)
    if customer.kind != "company":
        return key in names
    sites = {domain_of(c.website) for c in state.competitors} - {None}
    return key in names or domain_of(customer.url) in sites


def _candidates(state: SearchState) -> dict[int, list[FoundCustomer]]:
    """Everything that may be shown, by source slot."""
    early = state.early
    unwanted = _unwanted_names(state)
    customers = dict(early.customers)
    leads = dict(early.leads)
    if early.cities:
        cities = [early.cities[index] for index in sorted(early.cities)]
        customers[PLACE_SLOT] = [c for places, _ in cities for c in places]
        leads[PLACE_SLOT] = [lead for _, found in cities for lead in found]
    slots = {
        slot: [c for c in found if name_key(c.name) not in unwanted]
        for slot, found in customers.items()
    }
    for slot, found_leads in leads.items():
        slots[slot] = [*_companies(state, found_leads), *slots.get(slot, [])]
    return {
        slot: [c for c in found if not _is_competitor(state, c)] for slot, found in slots.items()
    }


def _append(state: SearchState, slot: int, customer: FoundCustomer) -> None:
    state.early.added += 1
    shown = with_real_proof(customer).model_copy(update={"checking": True})
    state.early.rows.append(Row((slot, state.early.added), shown))


def _fill(state: SearchState, slots: dict[int, list[FoundCustomer]]) -> None:
    """Drops rows that are no longer wanted, then adds new ones. One source
    takes at most half, so a quick one cannot fill the list before the others
    answer."""
    early = state.early
    allowed = {k for found in slots.values() for c in found for k in _keys(c)}
    for row in early.rows:
        # Once known as a competitor, no source may bring it back.
        if _is_competitor(state, row.customer):
            early.dropped |= _keys(row.customer)
    early.rows = [
        r
        for r in early.rows
        if _keys(r.customer) & allowed and not _keys(r.customer) & early.dropped
    ]
    seen = set(early.dropped)
    for shown in [*(r.customer for r in early.rows), *early.decided]:
        seen |= _keys(shown)
    most = max(1, early.size // 2)
    for slot in sorted(slots):
        used = sum(r.order[0] == slot for r in early.rows)
        for customer in slots[slot]:
            if len(early.rows) >= early.size or used >= most:
                break
            if _keys(customer) & seen:
                continue
            seen |= _keys(customer)
            _append(state, slot, customer)
            used += 1


async def _publish(state: SearchState) -> None:
    early = state.early
    waiting = [r.customer for r in sorted(early.rows, key=lambda r: r.order)]
    shown = [*early.decided, *waiting]
    if not shown and not early.published:
        return
    early.published = True
    await state.preview([c.model_copy(update={"rank": i + 1}) for i, c in enumerate(shown)])


@_guarded
async def add_leads(state: SearchState, slot: int, leads: Sequence[Lead]) -> None:
    """One company source has answered."""
    if not leads:
        return
    state.early.leads[slot] = list(leads)
    _fill(state, _candidates(state))
    await _publish(state)


@_guarded
async def places_read(
    state: SearchState, city: int, places: list[FoundCustomer], companies: list[Lead]
) -> None:
    """One city is read from the map; the competitors may not be known yet."""
    if not places and not companies:
        return
    state.early.cities[city] = (places, companies)
    _fill(state, _candidates(state))
    await _publish(state)


@_guarded
async def gathered(state: SearchState, stage: str) -> None:
    """The places or the groups step has ended: what it kept replaces what was
    read early."""
    early = state.early
    if stage == "places":
        early.cities.clear()
        early.customers[PLACE_SLOT] = [c for c in state.customers if c.kind == "place"]
        early.leads[PLACE_SLOT] = [lead for lead in state.leads if lead.source == OVERTURE]
    elif stage == "groups":
        early.customers[GROUP_SLOT] = [
            c for c in state.customers if c.kind in ("community", "person")
        ]
    else:
        return
    _fill(state, _candidates(state))
    await _publish(state)


@_guarded
async def refresh(state: SearchState) -> None:
    """The competitors are known: none of them stays on the list."""
    if not state.early.rows:
        return
    _fill(state, _candidates(state))
    await _publish(state)


@_guarded
async def shortlisted(state: SearchState) -> None:
    """The one list is made. Only what research will look at stays, and the
    list is filled up from its best."""
    early = state.early
    wanted = {k for c in state.customers for k in _keys(c)}
    early.rows = [r for r in early.rows if _keys(r.customer) & wanted]
    seen = {k for r in early.rows for k in _keys(r.customer)}
    for customer in state.customers:
        if len(early.rows) >= early.size:
            break
        if not _keys(customer) & seen:
            seen |= _keys(customer)
            _append(state, GROUP_SLOT + 1, customer)
    await _publish(state)


async def decided(
    state: SearchState, asked: Iterable[FoundCustomer], kept: list[FoundCustomer]
) -> None:
    """Research has decided about `asked` and keeps `kept`, which come first.
    The rest of the early list stays as checking."""
    if state.early.size <= 0:
        if kept:
            await state.preview(kept)
        return
    await _decided(state, list(asked), kept)


@_guarded
async def _decided(
    state: SearchState, asked: list[FoundCustomer], kept: list[FoundCustomer]
) -> None:
    early = state.early
    judged = {k for c in [*asked, *kept] for k in _keys(c)}
    early.rows = [r for r in early.rows if not _keys(r.customer) & judged]
    early.dropped |= judged - {k for c in kept for k in _keys(c)}
    early.decided = [c for c in early.decided if not _keys(c) & judged] + kept
    await _publish(state)
