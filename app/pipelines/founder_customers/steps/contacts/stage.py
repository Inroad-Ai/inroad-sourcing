"""Step 7, first half: a way to reach every customer kept, from the pages
step 6 already read. No request is made and no model is called. The second
half, a named buyer, is inroad-api's (graph/find_buyers.py there)."""

from __future__ import annotations

from collections.abc import Mapping

from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import ContactRoute, FoundCustomer
from app.pipelines.founder_customers.steps.contacts.rules import contact_for
from app.pipelines.founder_customers.steps.research.page_text import PageText


def _route(customer: FoundCustomer, pages: list[PageText]) -> ContactRoute:
    """The way to reach it, keeping what step 6 found of its people."""
    return contact_for(customer, pages).model_copy(
        update={
            "buyer_id": customer.contact.buyer_id,
            "people_found": customer.contact.people_found,
        }
    )


def with_routes(
    customers: list[FoundCustomer], pages: Mapping[str, list[PageText]]
) -> list[FoundCustomer]:
    """Each customer with its way to reach it. Also used for the customers
    shown while the search still runs, so they look as they will at the end."""
    return [
        c.model_copy(update={"contact": _route(c, pages.get(c.url or "", []))}) for c in customers
    ]


class ContactStage:
    name = "contacts"

    async def run(self, state: SearchState) -> None:
        state.customers = with_routes(state.customers, state.pages)
        state.usage["customers_with_contact"] = sum(
            c.contact.route != "none" for c in state.customers
        )
