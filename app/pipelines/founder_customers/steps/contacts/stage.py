"""Step 7, first half: a way to reach every customer kept, from the pages
step 6 already read. No request is made and no model is called. The second
half, a named buyer, is inroad-api's (graph/find_buyers.py there)."""

from __future__ import annotations

from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.steps.contacts.rules import contact_for


class ContactStage:
    name = "contacts"

    async def run(self, state: SearchState) -> None:
        state.customers = [
            c.model_copy(update={"contact": contact_for(c, state.pages.get(c.url or "", []))})
            for c in state.customers
        ]
        state.usage["customers_with_contact"] = sum(
            c.contact.route != "none" for c in state.customers
        )
