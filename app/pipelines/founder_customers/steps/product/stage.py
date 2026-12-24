"""Reads a founder's own website and suggests the Your product rows.

The job seeker's company research does the reading: discovery, our own
fetcher first (robots.txt), Olostep only for the gaps it leaves, and the
company profile and products extractors with checked quotes. Here it runs
with the product setting (setting.py). Then one summary call (prompt.py)
and code checks (rules.py)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from app.domain.extraction import ValidatedFact
from app.domain.llm import LLMError, StructuredLLMProvider
from app.domain.website_crawl import CleanDocument
from app.pipelines.founder_customers.schemas.product_read import ProductSuggestion, ReadPage
from app.pipelines.founder_customers.shared.model_calls import ask, data_room
from app.pipelines.founder_customers.steps.product import setting
from app.pipelines.founder_customers.steps.product.prompt import (
    SYSTEM_PROMPT,
    ProductAnswer,
    source_data,
)
from app.pipelines.founder_customers.steps.product.rules import suggest
from app.services.extraction import CompanyExtractionService
from app.services.source_augmentation import SourceAugmentationService
from app.services.website_crawl import WebsiteCrawlService
from app.services.website_discovery import WebsiteDiscoveryService

logger = logging.getLogger(__name__)

NOTE_NO_PAGES = (
    "We could not read enough text on that website. Check the address, or fill the rows in by hand."
)
NOTE_NO_MODEL = "The AI model was not available, so only the facts our checks found are filled in."
RATE_LIMIT_WAIT_SECONDS = 20.0


@dataclass
class ProductReadOutcome:
    product: ProductSuggestion | None
    pages: list[ReadPage] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class ProductReader:
    def __init__(
        self,
        *,
        llm: StructuredLLMProvider | None,
        extraction_llm: StructuredLLMProvider | None,
        read_id: uuid.UUID,
        augmentation: SourceAugmentationService | None,
        max_input: int,
    ) -> None:
        self._llm = llm
        self._extraction_llm = extraction_llm
        self._read_id = read_id
        self._augmentation = augmentation
        self._max_input = max_input
        self._discovery = WebsiteDiscoveryService(policy=setting.DISCOVERY)
        self._crawl = WebsiteCrawlService(policy=setting.CRAWL)

    async def read(self, domain: str) -> ProductReadOutcome:
        discovery = setting.product_pages(await self._discovery.discover(domain))
        crawl = await self._crawl.crawl(discovery)
        if self._augmentation is not None:
            crawl = await self._augmentation.augment(discovery, crawl)
        # The crawl follows links, so careers or translated pages can come back.
        documents = [
            d
            for d in crawl.documents
            if d.clean_text.strip() and setting.describes_product(d.final_url, d.page_type)
        ]
        pages = [
            ReadPage(url=d.final_url, title=d.title, page_type=d.page_type.value) for d in documents
        ]
        if sum(len(d.clean_text) for d in documents) < 200:
            return ProductReadOutcome(product=None, pages=pages, notes=[NOTE_NO_PAGES])

        facts, urls = await self._facts(documents)
        answer = await self._summary(documents, facts)
        notes = [] if answer is not None else [NOTE_NO_MODEL]
        return ProductReadOutcome(
            product=suggest(answer, facts, documents, urls), pages=pages, notes=notes
        )

    async def _facts(
        self, documents: list[CleanDocument]
    ) -> tuple[list[ValidatedFact], dict[uuid.UUID, str]]:
        if self._extraction_llm is None:
            return [], {}
        service = CompanyExtractionService(
            provider=self._extraction_llm, research_run_id=self._read_id, policy=setting.EXTRACTION
        )
        try:
            result = await service.extract(documents, skip=setting.SKIP_EXTRACTORS)
        except LLMError as exc:
            logger.warning(
                "product_read.extraction_failed", extra={"extra_fields": {"code": exc.code}}
            )
            return [], {}
        by_url = {d.normalized_url: d.final_url for d in documents}
        urls = {doc_id: by_url[n] for n, doc_id in result.document_ids.items() if n in by_url}
        return result.facts, urls

    async def _summary(
        self, documents: list[CleanDocument], facts: list[ValidatedFact]
    ) -> ProductAnswer | None:
        if self._llm is None:
            return None
        room = data_room(SYSTEM_PROMPT, ProductAnswer, max_input=self._max_input)
        try:
            return await ask(
                self._llm,
                system_prompt=SYSTEM_PROMPT,
                source_data=source_data(documents, facts, room=room),
                schema=ProductAnswer,
                rate_limit_wait=RATE_LIMIT_WAIT_SECONDS,
            )
        except LLMError as exc:
            logger.warning(
                "product_read.summary_failed", extra={"extra_fields": {"code": exc.code}}
            )
            return None
