"""Reaches employers that are not on the ATS boards discovery searches:
Gemini reads open-web search results for the companies hiring, and reads a
company's own careers page for its openings. Most Pakistani employers fall
here (2026-10-31: Arbisoft, 10Pearls, Systems Ltd and others show no ATS
link).

Precision rules, the same as everywhere in discovery: every company and
every opening must come with a quote found verbatim in what the model was
given, a company must come from a result URL the search returned, and a
model error or a spent budget yields nothing, never a guess. What comes out
here is still only a candidate: CandidateProof proves it."""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from typing import TypeVar

from pydantic import BaseModel

from app.ats.normalize import build_job
from app.discovery.company_candidates import THIRD_PARTY_DOMAINS, relevant_title
from app.domain.company_discovery import Candidate, CandidateSource, HitEvidence
from app.domain.job_board import NormalizedJob
from app.domain.llm import LLMError, StructuredLLMProvider
from app.domain.olostep import SearchHit
from app.extraction.prompts import CAREERS_POSTINGS_PROMPT, OPEN_WEB_HIRING_PROMPT
from app.extraction.schemas import CareersPageExtraction, EvidenceQuote, OpenWebHiringExtraction

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

# Stays under LLM_MAX_INPUT_TOKENS (8192) with the prompt: the provider's
# estimate refused 20,000 and even 11,000 characters of a real careers page
# (resend.com, 2026-11-02), so only the openings part is sent.
_MAX_PAGE_CHARS = 5_500
# Where a careers page's list of openings starts; perks and values come first.
_OPENINGS_START = re.compile(
    r"open (?:positions|roles)|current (?:openings|opportunities)|job openings"
    r"|(?:all|see) (?:open )?(?:jobs|roles|positions)|we'?re hiring",
    re.I,
)
# Job sites' own names, as a model might return them for a listing.
_JOB_SITE_NAMES = frozenset(domain.split(".")[0] for domain in THIRD_PARTY_DOMAINS) | {
    "confidential",
    "undisclosed",
    "anonymous",
    "stealth",
}


class OpenWebReader:
    def __init__(self, llm: StructuredLLMProvider) -> None:
        self._llm = llm

    async def companies_from_hits(
        self, hits: list[SearchHit], *, roles: tuple[str, ...], query_index: int
    ) -> list[Candidate]:
        if not hits:
            return []
        source = _format_hits(hits)
        extraction = await self._extract(OPEN_WEB_HIRING_PROMPT, source, OpenWebHiringExtraction)
        if extraction is None:
            return []
        by_url = {hit.url: hit for hit in hits}
        candidates: dict[str, Candidate] = {}
        for company in extraction.companies:
            hit = by_url.get(company.source_url)
            name = " ".join(company.company_name.split())
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if (
                hit is None
                or not key
                or key in _JOB_SITE_NAMES
                or not _quoted(company.evidence, source)
                or not relevant_title(company.role_title, roles)
                or key in candidates
            ):
                continue
            candidates[key] = Candidate(
                source=CandidateSource.OPEN_WEB,
                company_name=name,
                role_titles=[company.role_title],
                evidence=[
                    HitEvidence(
                        url=hit.url[:2048],
                        title=hit.title,
                        snippet=hit.description,
                        query_index=query_index,
                    )
                ],
            )
        return list(candidates.values())

    async def postings_from_careers_page(
        self, page_text: str, *, page_url: str, roles: tuple[str, ...] | None
    ) -> list[NormalizedJob]:
        """`roles` None keeps every opening (research); discovery passes the
        roles it searched for."""
        text = _openings_window(page_text)
        if not text.strip():
            return []
        extraction = await self._extract(CAREERS_POSTINGS_PROMPT, text, CareersPageExtraction)
        if extraction is None:
            return []
        jobs = []
        for posting in extraction.postings:
            if roles is not None and not relevant_title(posting.title, roles):
                continue
            if not _quoted(posting.evidence, text):
                continue
            job = build_job(
                external_id=_opening_id(page_url, posting.title, posting.location),
                title=posting.title,
                source_url=page_url,
                locations=[posting.location] if posting.location else [],
            )
            if job is not None:
                jobs.append(job)
        return jobs

    async def _extract(self, prompt: str, source: str, schema: type[T]) -> T | None:
        try:
            result = await self._llm.generate_structured(
                system_prompt=prompt, source_data=source, schema=schema
            )
        except LLMError as exc:
            # A failed or refused call costs this source, never the run.
            logger.warning(
                "open_web.extraction_failed",
                extra={"extra_fields": {"error_class": type(exc).__name__}},
            )
            return None
        return result.value if isinstance(result.value, schema) else None


def _openings_window(page_text: str) -> str:
    """The page from its openings heading on, else from the top, capped."""
    start = _OPENINGS_START.search(page_text)
    return page_text[start.start() if start else 0 :][:_MAX_PAGE_CHARS]


def _format_hits(hits: list[SearchHit]) -> str:
    return "\n\n".join(
        f"RESULT {i}\nTITLE: {h.title or ''}\nSNIPPET: {h.description or ''}\nURL: {h.url}"
        for i, h in enumerate(hits, start=1)
    )


def _quoted(evidence: list[EvidenceQuote], source: str) -> bool:
    haystack = _normal(source)
    return any(q.quote.strip() and _normal(q.quote) in haystack for q in evidence)


def _normal(text: str) -> str:
    return unicodedata.normalize("NFKC", " ".join(text.split()))


def _opening_id(page_url: str, title: str, location: str | None) -> str:
    """Careers pages give no id: one is derived from where and what."""
    return hashlib.sha256(f"{page_url}|{title}|{location or ''}".encode()).hexdigest()[:32]
