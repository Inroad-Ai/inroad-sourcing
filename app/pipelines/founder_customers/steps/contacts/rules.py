"""How to reach one customer, from what is already known about it. Pure.

No person is named here. Named people come from the people collector, which
honours opt-outs and deletion, and inroad-api asks it directly: a name copied
into a search result would escape both."""

from __future__ import annotations

from collections.abc import Sequence

from app.pipelines.founder_customers.schemas.customer_search import ContactRoute, FoundCustomer
from app.pipelines.founder_customers.steps.research.page_text import PageText


def _first(values: Sequence[str]) -> str | None:
    return next((value for value in values if value), None)


def contact_for(customer: FoundCustomer, pages: Sequence[PageText]) -> ContactRoute:
    if customer.kind == "person":
        # Their channel, blog or profile page: where they are written to.
        return _linked("profile", customer.url)
    if customer.kind == "community":
        return _linked("join_link", _first([p.join_url for p in pages]) or customer.url)
    if link := _first([p.contact_url for p in pages]):
        return ContactRoute(route="contact_form", link=link)
    # The number itself is already on the customer.
    return ContactRoute(route="phone") if customer.phone else ContactRoute()


def _linked(route: str, link: str | None) -> ContactRoute:
    return ContactRoute.model_validate({"route": route, "link": link}) if link else ContactRoute()
