"""Persistence for crawled source documents. Bulk-insert per crawl, no
per-document transaction - a single crawl's documents are written
atomically alongside the run's completion (see app/jobs/research_company.py)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.website_crawl import CleanDocument
from app.models.source_document import SourceDocument


async def bulk_insert(
    db: AsyncSession,
    *,
    research_run_id: UUID,
    documents: list[CleanDocument],
    document_ids: dict[str, UUID] | None = None,
) -> None:
    """Does not commit - caller commits alongside mark_completed in the
    same transaction, so a run never ends up 'completed' with its
    documents missing.

    `document_ids` (normalized_url -> UUID), when given, pins each row's
    id to the value app/domain/extraction.py's assign_source_document_id
    already deterministically computed for it before extraction ran -
    this is what lets evidence_excerpts.source_document_id reference the
    right row even though that row didn't exist yet when the evidence was
    produced. Falls back to the column's own server_default
    (gen_random_uuid()) when not given, unchanged from PR #4 behavior."""
    for doc in documents:
        row_id = (document_ids or {}).get(doc.normalized_url)
        db.add(
            SourceDocument(
                **({"id": row_id} if row_id is not None else {}),
                research_run_id=research_run_id,
                normalized_url=doc.normalized_url,
                final_url=doc.final_url,
                canonical_url=doc.canonical_url,
                page_type=doc.page_type.value,
                depth=doc.depth,
                http_status=doc.http_status,
                content_type=doc.content_type,
                fetched_at=doc.fetched_at,
                raw_size_bytes=doc.raw_size_bytes,
                etag=doc.etag,
                last_modified=doc.last_modified,
                raw_content_hash=doc.raw_content_hash,
                clean_content_hash=doc.clean_content_hash,
                clean_text=doc.clean_text,
                clean_text_length=doc.clean_text_length,
                original_clean_text_length=doc.original_clean_text_length,
                truncated=doc.truncated,
                duplicate_of_urls=list(doc.duplicate_of_urls),
                metadata_=doc.metadata,
                parent_url=doc.parent_url,
                title=doc.title,
                description=doc.description,
                language=doc.language,
            )
        )
    await db.flush()


async def get_by_research_run_id(
    db: AsyncSession, *, research_run_id: UUID
) -> list[SourceDocument]:
    result = await db.execute(
        select(SourceDocument).where(SourceDocument.research_run_id == research_run_id)
    )
    return list(result.scalars().all())
