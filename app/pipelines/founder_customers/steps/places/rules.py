"""Turns places from our copy into customers. Pure."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from app.discovery.url_normalizer import normalize
from app.pipelines.founder_customers.core.removed import (
    REMOVED_COMPETITOR,
    REMOVED_EXCLUDED,
    REMOVED_GOVERNMENT,
)
from app.pipelines.founder_customers.db.places import PlaceRow
from app.pipelines.founder_customers.schemas.customer_search import FoundCustomer
from app.pipelines.founder_customers.shared.text import name_key
from app.pipelines.founder_customers.steps.companies.leads import OVERTURE, TRADE, Lead

# Shorter names would match the start of unrelated ones.
MIN_PREFIX_CHARS = 5
_GOVERNMENT = re.compile(r"\b(government|govt|municipal)\b", re.IGNORECASE)


def drop_reasons(
    rows: Iterable[PlaceRow],
    *,
    excluded_names: Iterable[str],
    competitor_names: Iterable[str],
    drop_government: bool,
) -> dict[str, str]:
    """Place id -> why it is not a customer. A place often adds its branch to
    the name ("Starbucks Soho"), so a name also matches as the start of one."""
    excluded = {name_key(n) for n in excluded_names} - {""}
    competitors = {name_key(n) for n in competitor_names} - {""}

    def named(key: str, names: set[str]) -> bool:
        return any(key == n or (len(n) >= MIN_PREFIX_CHARS and key.startswith(n)) for n in names)

    reasons: dict[str, str] = {}
    for row in rows:
        key = name_key(row.name)
        if named(key, excluded):
            reasons[row.id] = REMOVED_EXCLUDED
        elif named(key, competitors):
            reasons[row.id] = REMOVED_COMPETITOR
        elif drop_government and _GOVERNMENT.search(row.name):
            reasons[row.id] = REMOVED_GOVERNMENT
    return reasons


def _same_business(row: PlaceRow) -> set[str]:
    """Two rows that share any of these are one business: a place listed
    twice, or two branches."""
    keys = {row.id, f"site:{row.site}", f"name:{name_key(row.name)}"}
    return keys - {"site:None", "name:"}


def share(lists: Sequence[tuple[str, list[PlaceRow]]], limit: int) -> list[tuple[str, PlaceRow]]:
    """One place per customer type in turn, each business once."""
    picked: list[tuple[str, PlaceRow]] = []
    seen: set[str] = set()
    queues = [(type_id, iter(rows)) for type_id, rows in lists]
    while queues:
        for queue in list(queues):
            type_id, rows = queue
            row = next((r for r in rows if not _same_business(r) & seen), None)
            if row is None:
                queues.remove(queue)
                continue
            seen |= _same_business(row)
            picked.append((type_id, row))
            if len(picked) == limit:
                return picked
    return picked


def _address(row: PlaceRow) -> str | None:
    address = row.address
    if address and row.locality and row.locality.casefold() not in address.casefold():
        address = f"{address}, {row.locality}"
    return address or row.locality


def _what_it_is(row: PlaceRow, city: str) -> str:
    return f"{row.category.replace('_', ' ').capitalize()} in or near {city}"


def to_lead(type_id: str, row: PlaceRow, *, city: str) -> Lead:
    """A company of the customer's trade. It joins the other company searches,
    so one the web search also found is one company."""
    return Lead(
        source=OVERTURE,
        type_id=type_id,
        name=row.name,
        domain=row.site,
        match=_what_it_is(row, city),
        match_kind=TRADE,
        address=_address(row),
        phone=row.phone,
    )


def to_customer(type_id: str, row: PlaceRow, *, city: str, rank: int) -> FoundCustomer:
    website = row.website or ""
    has_site = row.site and website.startswith(("http://", "https://"))
    return FoundCustomer(
        kind="place",
        name=row.name,
        url=normalize(website) if has_site else None,
        customer_type=type_id,
        # What the map data says and no more: the need is checked later.
        why=f"{_what_it_is(row, city)}, listed in Overture Maps.",
        rank=rank,
        proof=[],
        found_by=[OVERTURE],
        address=_address(row),
        phone=row.phone,
    )
