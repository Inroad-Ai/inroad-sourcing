"""Read my site (founder journey): the product setting for the job seeker's
research, the checks on the summary call, the job and the HTTP contract."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from app.core.settings import settings
from app.domain.extraction import ExtractorType, FactType, ValidatedFact, VerifiedEvidence
from app.domain.llm import LLMBudgetExceededError, LLMCallBudget, LLMError
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import (
    DiscoveredPage,
    DiscoverySource,
    DiscoveryStats,
    PageType,
    SiteScope,
    WebsiteDiscoveryResult,
)
from app.pipelines.founder_customers.api import product_service
from app.pipelines.founder_customers.db import product_read as read_db
from app.pipelines.founder_customers.jobs import read_product as job
from app.pipelines.founder_customers.schemas.product_read import (
    ProductReadRequest,
    ProductSuggestion,
    ReadPage,
    Sourced,
)
from app.pipelines.founder_customers.shared.model_calls import BudgetShare
from app.pipelines.founder_customers.steps.product import stage as stage_module
from app.pipelines.founder_customers.steps.product.prompt import ProductAnswer, Quoted, Segment
from app.pipelines.founder_customers.steps.product.rules import suggest
from app.pipelines.founder_customers.steps.product.setting import product_pages
from app.pipelines.founder_customers.steps.product.stage import ProductReadOutcome
from tests.test_research_ownership import API, INTEL, as_, client, code, pool  # noqa: F401

HOME = (
    "Olostep. The web scraping API for AI. Get clean data from any website in seconds. "
    "Trusted by Merchkit and Gumloop. Plans start at $9 per month."
)


def doc(text: str, url: str = "https://olostep.com/", page_type: PageType = PageType.HOME):
    return CleanDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        canonical_url=None,
        page_type=page_type,
        depth=0,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=len(text),
        etag=None,
        last_modified=None,
        raw_content_hash="h",
        clean_content_hash="c",
        clean_text=text,
        clean_text_length=len(text),
        original_clean_text_length=len(text),
        truncated=False,
        title="Olostep",
        description=None,
        language="en",
        parent_url=None,
    )


def page(path: str, page_type: PageType) -> DiscoveredPage:
    url = f"https://olostep.com{path}"
    return DiscoveredPage(
        url=url,
        normalized_url=url,
        page_type=page_type,
        priority=10,
        discovered_via=DiscoverySource.HOMEPAGE,
        scope=SiteScope.ROOT_SITE,
    )


# --- product setting -------------------------------------------------------------------


def test_only_pages_about_the_product_are_read():
    discovery = WebsiteDiscoveryResult(
        domain="olostep.com",
        root_url="https://olostep.com/",
        pages=[
            page("/", PageType.HOME),
            page("/about", PageType.ABOUT),
            page("/customers", PageType.CUSTOMERS),
            page("/pricing", PageType.OTHER),
            page("/careers", PageType.CAREERS),
            page("/blog/launch", PageType.BLOG),
            page("/legal", PageType.OTHER),
            page("/fr/about", PageType.ABOUT),
            page("/pt-br/pricing", PageType.OTHER),
        ],
        discovered_at=datetime.now(UTC),
        stats=DiscoveryStats(),
        warnings=[],
    )

    kept = product_pages(discovery).pages

    assert [p.url.removeprefix("https://olostep.com") for p in kept] == [
        "/",
        "/about",
        "/customers",
        "/pricing",
    ]
    assert kept[-1].page_type is PageType.PRODUCT


# --- checks on the summary call ---------------------------------------------------------


def test_a_value_is_kept_only_with_words_found_on_a_page():
    answer = ProductAnswer(
        one_liner=Quoted(text="A web scraping API for AI", quote="The web scraping API for AI"),
        price=Quoted(text="From $9 a month", quote="Plans start at $9 per month"),
        strongest_claim=Quoted(text="Fastest on the market", quote="The fastest API on the market"),
    )

    product = suggest(answer, [], [doc(HOME)], {})

    assert product.one_liner == Sourced(
        value="A web scraping API for AI",
        quote="The web scraping API for AI",
        url="https://olostep.com/",
    )
    assert product.price is not None and product.price.value == "From $9 a month"
    assert product.strongest_claim is None


def test_customer_names_must_be_on_the_site():
    answer = ProductAnswer(customers_named=["Merchkit", "Gumloop", "Stripe", "Merchkit"])

    product = suggest(answer, [], [doc(HOME)], {})

    assert [c.value for c in product.customers_named] == ["Merchkit", "Gumloop"]


def test_segments_without_words_on_the_site_are_marked_as_judgement():
    answer = ProductAnswer(
        segments=[
            Segment(
                name="AI agent builders",
                why="They need live web data",
                quote="Get clean data from any website",
            ),
            Segment(name="Price tracking startups", why="They scrape shops", quote=""),
        ]
    )

    product = suggest(answer, [], [doc(HOME)], {})

    assert product.segments[0].url == "https://olostep.com/"
    assert (product.segments[1].quote, product.segments[1].url) == ("", "")


def test_without_the_summary_call_the_checked_facts_still_fill_rows():
    doc_id = uuid.uuid4()
    fact = ValidatedFact(
        fact_type=FactType.COMPANY_DESCRIPTION,
        value={"text": "A web scraping API"},
        identity_key="company_description",
        extractor_type=ExtractorType.COMPANY_PROFILE,
        extractor_version="v2",
        provider="fake",
        model="fake",
        evidence=[
            VerifiedEvidence(
                source_document_id=doc_id,
                excerpt="The web scraping API for AI",
                chunk_index=0,
                start_offset=None,
                end_offset=None,
            )
        ],
    )

    product = suggest(None, [fact], [doc(HOME)], {doc_id: "https://olostep.com/"})

    assert product.description == Sourced(
        value="A web scraping API", quote="The web scraping API for AI", url="https://olostep.com/"
    )


def test_a_website_without_a_scheme_gets_https():
    assert (
        ProductReadRequest(request_id="r", website="olostep.com").website == "https://olostep.com"
    )


# --- job -------------------------------------------------------------------------------


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    return db_session


class FakeReader:
    seen: list[str] = []

    def __init__(self, **_: object) -> None:
        pass

    async def read(self, domain: str) -> ProductReadOutcome:
        FakeReader.seen.append(domain)
        return ProductReadOutcome(
            product=ProductSuggestion(
                price=Sourced(
                    value="From $9", quote="Plans start at $9", url="https://olostep.com/"
                )
            ),
            pages=[ReadPage(url="https://olostep.com/", page_type="home")],
        )


async def _pending(db_session, request_id="p-1"):
    read, _ = await read_db.create_or_get_existing(
        db_session,
        caller_service="inroad-api",
        request_id=request_id,
        website="https://www.olostep.com",
    )
    return read


async def test_job_refuses_when_disabled(sessions, monkeypatch):
    monkeypatch.setattr(settings, "customer_search_enabled", False)
    read = await _pending(sessions)

    await job.read_product({}, str(read.id))

    await sessions.refresh(read)
    assert (read.status, read.error_code) == ("failed", "search_disabled")


async def test_job_saves_the_suggested_rows(sessions, monkeypatch):
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(job, "ProductReader", FakeReader)
    monkeypatch.setattr(job, "_llm", lambda budget: None)
    read = await _pending(sessions)

    await job.read_product({}, str(read.id))

    await sessions.refresh(read)
    assert read.status == "completed"
    assert FakeReader.seen[-1] == "olostep.com"
    assert read.result["product"]["price"]["value"] == "From $9"
    assert read.result["pages"][0]["url"] == "https://olostep.com/"


async def test_a_read_past_the_deadline_fails(sessions, monkeypatch):
    class Slow(FakeReader):
        async def read(self, domain: str) -> ProductReadOutcome:
            await asyncio.sleep(5)
            raise AssertionError

    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(job, "ProductReader", Slow)
    monkeypatch.setattr(job, "_llm", lambda budget: None)
    monkeypatch.setattr(job.setting, "DEADLINE_SECONDS", 0.05)
    read = await _pending(sessions)

    await job.read_product({}, str(read.id))

    await sessions.refresh(read)
    assert (read.status, read.error_code) == ("failed", "deadline_exceeded")


async def test_the_extractors_can_not_spend_the_summary_calls(sessions, monkeypatch):
    given: dict[str, object] = {}

    class Keeps(FakeReader):
        def __init__(self, **kwargs: object) -> None:
            given.update(kwargs)

    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(job, "ProductReader", Keeps)
    monkeypatch.setattr(job, "_llm", lambda budget: budget)
    read = await _pending(sessions)

    await job.read_product({}, str(read.id))

    whole, share = given["llm"], given["extraction_llm"]
    assert isinstance(whole, LLMCallBudget) and isinstance(share, BudgetShare)
    while True:
        try:
            share.reserve()
        except LLMBudgetExceededError:
            break
    assert whole.calls == job.setting.LLM_CALLS - job.setting.SUMMARY_CALLS
    for _ in range(job.setting.SUMMARY_CALLS):
        whole.reserve()


# --- HTTP ------------------------------------------------------------------------------


async def test_api_contract(pool, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(product_service, "get_redis_pool", lambda: pool)
    body = {"request_id": "read-1", "website": "olostep.com"}
    async with client() as c:
        created = await c.post("/v1/product-reads", json=body, headers=as_(API))
        again = await c.post("/v1/product-reads", json=body, headers=as_(API))
        mine = await c.get(f"/v1/product-reads/{created.json()['id']}", headers=as_(API))
        theirs = await c.get(f"/v1/product-reads/{created.json()['id']}", headers=as_(INTEL))
        extra = await c.post("/v1/product-reads", json={**body, "user_id": "u"}, headers=as_(API))

    assert created.status_code == 202 and created.json()["status"] == "pending"
    assert created.json()["website"] == "https://olostep.com"
    assert again.json()["id"] == created.json()["id"]
    assert len(pool.jobs) == 1 and pool.jobs[0][0] == "read_product"
    assert mine.status_code == 200 and mine.json()["product"] is None
    assert (theirs.status_code, code(theirs)) == (404, "product_read_not_found")
    assert extra.status_code == 422


async def test_api_is_off_with_customer_search(pool, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "customer_search_enabled", False)
    async with client() as c:
        response = await c.post(
            "/v1/product-reads",
            json={"request_id": "read-2", "website": "olostep.com"},
            headers=as_(API),
        )

    assert (response.status_code, code(response)) == (503, "product_read_disabled")


async def test_the_extractors_use_their_own_model_and_the_summary_the_other(monkeypatch):
    used: list[object] = []

    class Extraction:
        def __init__(self, *, provider: object, **_: object) -> None:
            used.append(provider)

        async def extract(self, documents, *, skip):
            raise LLMError("stop here")

    monkeypatch.setattr(stage_module, "CompanyExtractionService", Extraction)
    summary, extraction = object(), object()
    reader = stage_module.ProductReader(
        llm=summary,  # type: ignore[arg-type]
        extraction_llm=extraction,  # type: ignore[arg-type]
        read_id=uuid.uuid4(),
        augmentation=None,
        max_input=8192,
    )

    assert await reader._facts([doc(HOME)]) == ([], {})
    assert used == [extraction]
