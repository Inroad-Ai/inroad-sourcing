"""Fakes for the people search tests. Nothing here uses the network: Olostep
is the real client over httpx.MockTransport, the model is a fake that spends
the run's budget the way a provider does."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import httpx

from app.domain.llm import LLMCallBudget, LLMError, LLMStructuredResult
from app.domain.olostep import OlostepCallBudget
from app.net.olostep import OlostepClient
from app.pipelines.people_search.schemas.search import PeopleSearchBrief

OLOSTEP = "https://api.olostep.com/v1"

EVENT_URL = "https://lu.ma/fintech-karachi"
EVENT_PAGE = (
    "# Fintech Karachi Product Night\n\n"
    "Speakers: [Ayesha Khan](https://www.linkedin.com/in/ayesha-khan) is a Senior Product "
    "Manager at [Payfast](https://payfast.pk). Bilal Ahmed, Product Manager at SadaPay, "
    "will talk about onboarding. Our host is the Fintech Karachi team."
)
TEAM_URL = "https://sadapay.pk/about/team"
LIST_URL = "https://techblog.pk/top-10-fintech-startups"
LIST_PAGE = "1. [NayaPay](https://nayapay.com) 2. [Abhi](https://abhi.com.pk)"


def brief(**values: Any) -> PeopleSearchBrief:
    return PeopleSearchBrief.model_validate(
        {"who": "Product managers at fintech startups", "where": ["Karachi"], **values}
    )


PLAN = {
    "kinds": ["product_design_marketing", "made_up_kind"],
    "roles": ["Product Manager"],
    "role_synonyms": ["PM"],
    "topics": ["fintech"],
    "places": ["Karachi", "Pakistan"],
    "queries": ["fintech product managers", "fintech product speakers Karachi"],
    "too_vague": False,
    "widen_prompts": ["Which companies?"],
}

PEOPLE = [
    {
        "name": "Ayesha Khan",
        "title": "Senior Product Manager",
        "org": "Payfast",
        "quote": "Ayesha Khan is a Senior Product Manager at Payfast.",
        "page": 1,
    },
    {
        "name": "Bilal Ahmed",
        "title": "Product Manager",
        "org": "SadaPay",
        "quote": "made up words about Bilal Ahmed",
        "page": 1,
    },
    # Not on the page: the model invented him.
    {"name": "Omar Siddiqui", "title": "Product Manager", "org": "Abhi", "quote": "", "page": 1},
]


def on_their_pages(people: list[dict], data: str) -> list[dict]:
    """Each person on the page of `data` that names them, however the pages were
    grouped into calls. One that no page names stays on page 1: invented."""
    parts = re.split(r"^PAGE (\d+) \|", data, flags=re.MULTILINE)
    pages = dict(zip(map(int, parts[1::2]), parts[2::2], strict=True))
    return [
        p | {"page": next((n for n, text in pages.items() if p["name"] in text), 1)} for p in people
    ]


class FakeModel:
    """Answers by schema name, spending the budget before each call. With
    `find_pages` the people come on the page that names them."""

    def __init__(
        self,
        budget: LLMCallBudget | None = None,
        *,
        plan: dict | None = None,
        people: list[dict] | None = None,
        error: LLMError | None = None,
        find_pages: bool = False,
    ) -> None:
        self.budget = budget
        self.find_pages = find_pages
        self.answers = {"SearchPlan": plan or PLAN, "PagePeople": {"people": people or PEOPLE}}
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    async def generate_structured(self, *, system_prompt, source_data, schema):
        if self.budget is not None:
            self.budget.reserve()
        self.calls.append((schema.__name__, system_prompt, source_data))
        if self.error is not None:
            raise self.error
        answer = self.answers[schema.__name__]
        if self.find_pages and "people" in answer:
            answer = {"people": on_their_pages(answer["people"], source_data)}
        return LLMStructuredResult(
            value=schema.model_validate(answer),
            provider="fake",
            model="fake",
            input_tokens=10,
            output_tokens=5,
            latency_ms=1,
        )


def hits_for(query: str) -> list[dict]:
    return [
        {"url": EVENT_URL, "title": "Fintech Karachi Product Night: speakers"},
        {"url": TEAM_URL, "title": "Our team | SadaPay"},
        {"url": LIST_URL, "title": "Top 10 fintech startups in Pakistan"},
        {"url": "https://www.linkedin.com/in/someone", "title": "Someone | LinkedIn"},
    ]


def pages_by_url() -> dict[str, str]:
    return {EVENT_URL: EVENT_PAGE, LIST_URL: LIST_PAGE, TEAM_URL: "Team page"}


class OlostepFake:
    """Answers /searches and /scrapes; records every request it received."""

    def __init__(
        self,
        search: Callable[[str], list[dict]] = hits_for,
        pages: dict[str, str] | None = None,
        status: int = 200,
    ) -> None:
        self.search = search
        self.pages = pages if pages is not None else pages_by_url()
        self.status = status
        self.requests: list[tuple[str, dict]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        path = request.url.path.rsplit("/", 1)[-1]
        self.requests.append((path, body))
        if self.status != 200:
            return httpx.Response(self.status, json={})
        if path == "searches":
            return httpx.Response(200, json={"result": {"links": self.search(body["query"])}})
        text = self.pages.get(body["url_to_scrape"])
        if text is None:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"result": {"markdown_content": text}})

    def client(self, budget: OlostepCallBudget) -> OlostepClient:
        async def no_sleep(_: float) -> None:
            return None

        return OlostepClient(
            api_key="test-key",
            base_url=OLOSTEP,
            budget=budget,
            transport=httpx.MockTransport(self.handler),
            sleep=no_sleep,
        )

    def count(self, path: str) -> int:
        return sum(1 for p, _ in self.requests if p == path)
