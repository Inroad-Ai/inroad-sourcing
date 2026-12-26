"""Joining register leads into one company per website. Pure: no network,
no database. Live sources win over the company file, which is only a
starting list; nothing is guessed: no website means no company."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from app.pipelines.industry_explore.core.industry_list import (
    PROVENANCE_HINTS,
    Industry,
    hint_matches,
)
from app.pipelines.industry_explore.db.companies import LeadRow
from app.pipelines.industry_explore.shared.text import clip, content_hash, squash

COMPANY_FILE = "company_dataset"
HOMEPAGE = "homepage"


def normal_domain(domain: str) -> str:
    return domain.strip().lower().removeprefix("www.").rstrip(".")


def hint_fits(industry: Industry, row: LeadRow) -> bool:
    """The hint counts unless it only says where the row came from; tags and
    industries always count."""
    hint = row.hint or ""
    if hint and not PROVENANCE_HINTS.search(hint) and hint_matches(industry, hint):
        return True
    return hint_matches(industry, row.tags or "")


@dataclass
class CompanyDraft:
    domain: str
    name: str
    description: str | None = None
    description_source: str | None = None
    description_url: str | None = None
    hints: list[str] = field(default_factory=list)
    sources: list[dict[str, str | None]] = field(default_factory=list)
    live: bool = False

    def row(self, *, max_description: int) -> dict[str, object]:
        description = clip(self.description, max_description) or None
        return {
            "domain": self.domain,
            "name": self.name,
            "description": description,
            "description_source": self.description_source if description else None,
            "description_url": self.description_url if description else None,
            "hints": clip("; ".join(self.hints), 300) or None,
            "sources": self.sources,
            "content_hash": content_hash(self.name, description),
        }


def merge(
    industry: Industry, rows: Iterable[LeadRow], portfolios: Mapping[str, list[str]]
) -> dict[str, CompanyDraft]:
    """One draft per domain. Rows are read newest first; a live row replaces
    a company-file name and description, never the other way round."""
    drafts: dict[str, CompanyDraft] = {}
    for row in rows:
        if not row.domain or not hint_fits(industry, row):
            continue
        domain = normal_domain(row.domain)
        live = row.source != COMPANY_FILE
        draft = drafts.get(domain)
        if draft is None:
            draft = drafts[domain] = CompanyDraft(domain=domain, name=squash(row.name), live=live)
        elif live and not draft.live:
            draft.name, draft.live = squash(row.name), True
            draft.description = draft.description_source = draft.description_url = None
        if row.description and draft.description is None and (live or not draft.live):
            draft.description = squash(row.description)
            draft.description_source = row.source
            draft.description_url = row.url
        if row.source not in {source["source"] for source in draft.sources}:
            draft.sources.append({"source": row.source, "url": row.url})
        hint = squash(row.hint)
        if hint and not PROVENANCE_HINTS.search(hint) and hint not in draft.hints:
            draft.hints.append(hint)
    for domain, investors in portfolios.items():
        draft = drafts.get(domain)
        if draft is None:
            continue
        for slug in investors:
            source = f"portfolio:{slug}"
            if source not in {s["source"] for s in draft.sources}:
                draft.sources.append({"source": source, "url": None})
    return drafts
