"""Olostep's rendered markdown -> the same CleanDocument the crawler's HTML
cleaner produces, so extraction, evidence verification and persistence treat
both providers alike. Pure. Links keep their text and lose their targets;
images go; headings, emphasis and list markers are stripped. Provenance goes
in `metadata`, which source_documents already stores."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime

from app.domain.olostep import ACQUIRED_VIA_OLOSTEP, OlostepOperation
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType

_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_LIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+", re.M)
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|`)")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}.*$", re.M)
_TITLE = re.compile(r"^\s{0,3}#\s+(.+)$", re.M)


def markdown_to_text(markdown: str) -> str:
    text = _IMAGE.sub("", markdown)
    text = _LINK.sub(r"\1", text)
    text = _TABLE_RULE.sub("", text)
    text = _HEADING.sub("", text)
    text = _LIST.sub("", text)
    text = _EMPHASIS.sub("", text)
    text = text.replace("|", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def document_from_markdown(
    *,
    url: str,
    normalized_url: str,
    page_type: PageType,
    markdown: str,
    fetched_at: datetime,
    max_chars: int,
    operation: OlostepOperation,
    reason: str,
) -> CleanDocument:
    text = markdown_to_text(markdown)
    truncated = len(text) > max_chars
    clean_text = text[:max_chars] if truncated else text
    title_match = _TITLE.search(markdown)
    raw = markdown.encode("utf-8")
    return CleanDocument(
        url=url,
        final_url=url,
        normalized_url=normalized_url,
        canonical_url=None,
        page_type=page_type,
        depth=0,
        http_status=200,
        content_type="text/markdown",
        fetched_at=fetched_at,
        raw_size_bytes=len(raw),
        etag=None,
        last_modified=None,
        raw_content_hash=hashlib.sha256(raw).hexdigest(),
        clean_content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        clean_text=clean_text,
        clean_text_length=len(clean_text),
        original_clean_text_length=len(text),
        truncated=truncated,
        title=markdown_to_text(title_match.group(1)) if title_match else None,
        description=None,
        language=None,
        parent_url=None,
        metadata={
            "acquired_via": ACQUIRED_VIA_OLOSTEP,
            "olostep_operation": operation.value,
            "olostep_reason": reason,
            "acquired_at": fetched_at.isoformat(),
        },
    )
