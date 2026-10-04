"""app/extraction/planner.py: document selection (routing by PageType,
exclusion, truncation tolerance) and task planning (chunk/task budget
enforcement, deterministic ordering)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.domain.extraction import DEFAULT_EXTRACTION_POLICY, ExtractionPolicy, ExtractorType
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType
from app.extraction.planner import plan_tasks, select_documents


def _doc(
    url: str,
    *,
    page_type: PageType,
    clean_text: str = "x" * 1000,
    depth: int = 0,
) -> CleanDocument:
    return CleanDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        canonical_url=None,
        page_type=page_type,
        depth=depth,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=len(clean_text),
        etag=None,
        last_modified=None,
        raw_content_hash="h",
        clean_content_hash="c",
        clean_text=clean_text,
        clean_text_length=len(clean_text),
        original_clean_text_length=len(clean_text),
        truncated=False,
        title=None,
        description=None,
        language=None,
        parent_url=None,
    )


def test_selects_only_routable_page_types():
    docs = [
        _doc("https://a.com/about", page_type=PageType.ABOUT),
        _doc("https://a.com/blog", page_type=PageType.BLOG),
        _doc("https://a.com/news", page_type=PageType.NEWS),
    ]
    selected = select_documents(docs, policy=DEFAULT_EXTRACTION_POLICY)
    assert [d.normalized_url for d in selected] == ["https://a.com/about"]


def test_excludes_near_empty_documents():
    docs = [
        _doc("https://a.com/about", page_type=PageType.ABOUT, clean_text="short"),
        _doc("https://a.com/company", page_type=PageType.COMPANY, clean_text="x" * 1000),
    ]
    selected = select_documents(docs, policy=DEFAULT_EXTRACTION_POLICY)
    assert [d.normalized_url for d in selected] == ["https://a.com/company"]


def test_truncated_document_still_eligible():
    doc = _doc("https://a.com/about", page_type=PageType.ABOUT)
    truncated = CleanDocument(**{**doc.__dict__, "truncated": True})
    selected = select_documents([truncated], policy=DEFAULT_EXTRACTION_POLICY)
    assert len(selected) == 1


def test_max_documents_cap_enforced():
    docs = [_doc(f"https://a.com/about{i}", page_type=PageType.ABOUT) for i in range(5)]
    policy = ExtractionPolicy(max_documents=2)
    selected = select_documents(docs, policy=policy)
    assert len(selected) == 2


def test_deterministic_ordering_is_stable_across_calls():
    docs = [
        _doc("https://a.com/team", page_type=PageType.TEAM),
        _doc("https://a.com/about", page_type=PageType.ABOUT),
        _doc("https://a.com/careers", page_type=PageType.CAREERS),
    ]
    first = [d.normalized_url for d in select_documents(docs, policy=DEFAULT_EXTRACTION_POLICY)]
    second = [d.normalized_url for d in select_documents(docs, policy=DEFAULT_EXTRACTION_POLICY)]
    assert first == second
    # ABOUT outranks CAREERS outranks TEAM per _PAGE_TYPE_PRIORITY.
    assert first == ["https://a.com/about", "https://a.com/careers", "https://a.com/team"]


def test_no_duplicate_normalized_url_in_selection():
    docs = [_doc("https://a.com/about", page_type=PageType.ABOUT)]
    selected = select_documents(docs * 1, policy=DEFAULT_EXTRACTION_POLICY)
    urls = [d.normalized_url for d in selected]
    assert len(urls) == len(set(urls))


def test_plan_tasks_routes_to_correct_extractor():
    doc = _doc("https://a.com/careers", page_type=PageType.CAREERS)
    document_ids = {doc.normalized_url: uuid.uuid4()}
    tasks, chunks_created = plan_tasks(
        [doc], document_ids=document_ids, policy=DEFAULT_EXTRACTION_POLICY
    )
    assert chunks_created >= 1
    assert all(t.extractor_type is ExtractorType.HIRING for t in tasks)


def test_plan_tasks_enforces_per_extractor_task_limit():
    docs = [_doc(f"https://a.com/about{i}", page_type=PageType.ABOUT) for i in range(50)]
    document_ids = {d.normalized_url: uuid.uuid4() for d in docs}
    policy = ExtractionPolicy(
        max_documents=50, max_total_chunks=50, per_extractor_task_limit=5, max_total_tasks=50
    )
    tasks, _ = plan_tasks(docs, document_ids=document_ids, policy=policy)
    company_profile_tasks = [t for t in tasks if t.extractor_type is ExtractorType.COMPANY_PROFILE]
    assert len(company_profile_tasks) == 5


def test_plan_tasks_enforces_max_total_tasks():
    docs = [_doc(f"https://a.com/about{i}", page_type=PageType.ABOUT) for i in range(50)]
    document_ids = {d.normalized_url: uuid.uuid4() for d in docs}
    policy = ExtractionPolicy(
        max_documents=50, max_total_chunks=50, per_extractor_task_limit=50, max_total_tasks=10
    )
    tasks, _ = plan_tasks(docs, document_ids=document_ids, policy=policy)
    assert len(tasks) <= 10


def test_plan_tasks_enforces_max_total_chunks():
    docs = [_doc(f"https://a.com/about{i}", page_type=PageType.ABOUT) for i in range(50)]
    document_ids = {d.normalized_url: uuid.uuid4() for d in docs}
    policy = ExtractionPolicy(max_documents=50, max_total_chunks=10, max_total_tasks=1000)
    _, chunks_created = plan_tasks(docs, document_ids=document_ids, policy=policy)
    assert chunks_created <= 10


def test_plan_tasks_empty_documents_produces_no_tasks():
    tasks, chunks_created = plan_tasks([], document_ids={}, policy=DEFAULT_EXTRACTION_POLICY)
    assert tasks == []
    assert chunks_created == 0


def test_unroutable_page_type_produces_no_tasks():
    doc = _doc("https://a.com/blog", page_type=PageType.BLOG)
    document_ids = {doc.normalized_url: uuid.uuid4()}
    tasks, _ = plan_tasks([doc], document_ids=document_ids, policy=DEFAULT_EXTRACTION_POLICY)
    assert tasks == []
