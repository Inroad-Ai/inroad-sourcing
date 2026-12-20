"""Step 7, first half: a way to reach every customer kept, from the pages
step 6 already read. No request is made and no model is called. The second
half, a named buyer, is inroad-api's (graph/find_buyers.py there)."""

from __future__ import annotations

from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import ContactRoute, FoundCustomer
from app.pipelines.founder_customers.steps.contacts.rules import contact_for
from app.pipelines.founder_customers.steps.research.page_text import PageText


class ContactStage:
    name = "contacts"

    @staticmethod
    def _route(customer: FoundCustomer, pages: list[PageText]) -> ContactRoute:
        """The way to reach it, keeping what step 6 found of its people."""
        return contact_for(customer, pages).model_copy(
            update={
                "buyer_id": customer.contact.buyer_id,
                "people_found": customer.contact.people_found,
            }
        )

    async def run(self, state: SearchState) -> None:
        state.customers = [
            c.model_copy(update={"contact": self._route(c, state.pages.get(c.url or "", []))})
            for c in state.customers
        ]
        state.usage["customers_with_contact"] = sum(
            c.contact.route != "none" for c in state.customers
        )
