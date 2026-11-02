"""Pure rules for the structured research dossier (schema version 2): which
category a fact belongs to, how coverage is stated, how long each category
stays fresh, and how current a stored job posting is. No SQLAlchemy, no
Pydantic: app/services/research_dossier.py assembles the response from
these.

Coverage is a statement about what this research did, never about the
company. "not_found" means the relevant pages were read and stated nothing;
it is not "the company has no leadership" or "the company is not hiring".
"not_researched" means no page for the category was found to read at all."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.domain.extraction import PAGE_TYPE_EXTRACTORS, ExtractorType, FactType
from app.domain.website_discovery import PageType

DOSSIER_SCHEMA_VERSION = 2


class Category(StrEnum):
    OVERVIEW = "overview"
    PRODUCTS = "products"
    LEADERSHIP = "leadership"
    ENGINEERING = "engineering"
    HIRING = "hiring"
    JOB_OPENINGS = "job_openings"


class CoverageStatus(StrEnum):
    NOT_RESEARCHED = "not_researched"
    NOT_FOUND = "not_found"
    FOUND_VERIFIED = "found_verified"
    FOUND_UNCERTAIN = "found_uncertain"
    COLLECTION_FAILED = "collection_failed"


CATEGORY_EXTRACTOR: dict[Category, ExtractorType] = {
    Category.OVERVIEW: ExtractorType.COMPANY_PROFILE,
    Category.PRODUCTS: ExtractorType.PRODUCTS,
    Category.LEADERSHIP: ExtractorType.LEADERSHIP,
    Category.ENGINEERING: ExtractorType.ENGINEERING,
    Category.HIRING: ExtractorType.HIRING,
}

FACT_CATEGORY: dict[FactType, Category] = {
    FactType.COMPANY_NAME: Category.OVERVIEW,
    FactType.COMPANY_DESCRIPTION: Category.OVERVIEW,
    FactType.INDUSTRY: Category.OVERVIEW,
    FactType.BUSINESS_MODEL: Category.OVERVIEW,
    FactType.HEADQUARTERS: Category.OVERVIEW,
    FactType.FOUNDED_YEAR: Category.OVERVIEW,
    FactType.MISSION: Category.OVERVIEW,
    FactType.COMPANY_VALUE: Category.OVERVIEW,
    FactType.COMPANY_SIZE: Category.OVERVIEW,
    FactType.TARGET_CUSTOMER: Category.PRODUCTS,
    FactType.PRODUCT: Category.PRODUCTS,
    FactType.TECHNOLOGY: Category.ENGINEERING,
    FactType.ENGINEERING_PRACTICE: Category.ENGINEERING,
    FactType.HIRING_STATUS: Category.HIRING,
    FactType.HIRING_AREA: Category.HIRING,
    FactType.WORKPLACE_POLICY: Category.HIRING,
    FactType.BENEFIT: Category.HIRING,
    FactType.LEADER: Category.LEADERSHIP,
}

# How long a completed run's findings are reused before a caller should ask
# for new research. Hiring moves fastest; the shortest window is what a
# caller reusing one run for everything should use (RESEARCH_REUSE_WINDOW).
CATEGORY_FRESHNESS: dict[Category, timedelta] = {
    Category.OVERVIEW: timedelta(days=7),
    Category.PRODUCTS: timedelta(days=7),
    Category.LEADERSHIP: timedelta(days=7),
    Category.ENGINEERING: timedelta(days=14),
    Category.HIRING: timedelta(days=1),
    Category.JOB_OPENINGS: timedelta(days=1),
}
RESEARCH_REUSE_WINDOW = min(CATEGORY_FRESHNESS.values())

_NO_PAGE = {
    Category.OVERVIEW: "the homepage and about pages could not be read",
    Category.PRODUCTS: "no product page was found on the company's site",
    Category.LEADERSHIP: "no leadership or team page was found on the company's site",
    Category.ENGINEERING: "no engineering page was found on the company's site",
    Category.HIRING: "no careers or jobs page was found on the company's site",
}
_NOTHING_STATED = {
    Category.OVERVIEW: "the pages read state no company facts",
    Category.PRODUCTS: "the product pages read name no products",
    Category.LEADERSHIP: "the team pages read name no leaders",
    Category.ENGINEERING: "the engineering pages read state no technology facts",
    Category.HIRING: "the careers pages read make no hiring statement",
}


@dataclass(frozen=True)
class Coverage:
    status: CoverageStatus
    reason: str
    items: int = 0


def extractors_for_pages(page_types: Iterable[str]) -> set[ExtractorType]:
    """The extractors the run's fetched pages could feed."""
    found: set[ExtractorType] = set()
    for value in page_types:
        try:
            found.update(PAGE_TYPE_EXTRACTORS.get(PageType(value), ()))
        except ValueError:
            continue
    return found


def fact_coverage(
    category: Category,
    *,
    items: int,
    page_available: bool,
    extractor_failed: bool,
    conflicted: bool,
) -> Coverage:
    if items:
        if conflicted:
            return Coverage(
                CoverageStatus.FOUND_UNCERTAIN, "pages disagree on at least one value", items
            )
        return Coverage(
            CoverageStatus.FOUND_VERIFIED,
            "every value has an excerpt checked against the page it came from",
            items,
        )
    if extractor_failed:
        return Coverage(
            CoverageStatus.COLLECTION_FAILED, "reading the relevant pages failed for this run"
        )
    if not page_available:
        return Coverage(CoverageStatus.NOT_RESEARCHED, _NO_PAGE[category])
    return Coverage(CoverageStatus.NOT_FOUND, _NOTHING_STATED[category])


class JobAvailability(StrEnum):
    # Seen by the board's latest scan that proved the whole listing arrived.
    LISTED_IN_LATEST_COMPLETE_SCAN = "listed_in_latest_complete_scan"
    # Seen by the latest scan, which could not prove it saw everything.
    LISTED_IN_LATEST_SCAN = "listed_in_latest_scan"
    # Open on record but missing from the latest scan: possibly filled.
    # Never treated as closed (closing needs two complete absences).
    NOT_SEEN_IN_LATEST_SCAN = "not_seen_in_latest_scan"
    # Read off the company's own careers page by the run, when it links no
    # job board: as current as that run, with no board state behind it.
    LISTED_ON_CAREERS_PAGE = "listed_on_careers_page"


def job_availability(
    *,
    last_seen_at: datetime,
    board_last_checked_at: datetime | None,
    board_last_complete_scan_at: datetime | None,
) -> JobAvailability:
    if board_last_complete_scan_at is not None and last_seen_at >= board_last_complete_scan_at:
        return JobAvailability.LISTED_IN_LATEST_COMPLETE_SCAN
    if board_last_checked_at is None or last_seen_at >= board_last_checked_at:
        return JobAvailability.LISTED_IN_LATEST_SCAN
    return JobAvailability.NOT_SEEN_IN_LATEST_SCAN


def openings_coverage(
    *,
    boards: int,
    ingestion_ran: bool,
    scans_failed: int,
    openings: int,
    careers_page_openings: int = 0,
) -> Coverage:
    if openings:
        return Coverage(
            CoverageStatus.FOUND_VERIFIED,
            "listed on the company's own job board, linked from its site",
            openings,
        )
    if careers_page_openings:
        return Coverage(
            CoverageStatus.FOUND_VERIFIED,
            "listed on the company's own careers page",
            careers_page_openings,
        )
    if not ingestion_ran:
        return Coverage(CoverageStatus.NOT_RESEARCHED, "job board ingestion is turned off")
    if boards == 0:
        return Coverage(
            CoverageStatus.NOT_RESEARCHED,
            "no supported job board (Greenhouse, Lever, Ashby) is linked from the company's site",
        )
    if scans_failed and scans_failed >= boards:
        return Coverage(
            CoverageStatus.COLLECTION_FAILED, "the company's job boards could not be read"
        )
    return Coverage(CoverageStatus.NOT_FOUND, "the company's job boards list no openings right now")
