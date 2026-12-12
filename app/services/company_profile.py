"""A company's name and one-line description, read from its own homepage.
Public data only: the caller sends a domain and nothing about a person."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from bs4 import BeautifulSoup
from bs4.element import Tag

from app.core.errors import AppError
from app.domain.budget import JobBoardBudget
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY
from app.net.fetcher import FetchError, SafeFetcher
from app.schemas.company_profile import CompanyProfile
from app.utils.domain import research_target

POLICY = DEFAULT_JOB_BOARD_POLICY
_TITLE_SEPARATORS = re.compile(r"\s+[|–—·-]\s+")
_MAX_NAME = 80
_MAX_DESCRIPTION = 300


def _meta(soup: BeautifulSoup, **attrs: str) -> str | None:
    tag = soup.find("meta", attrs=attrs)
    content = tag.get("content") if isinstance(tag, Tag) else None
    return content.strip() or None if isinstance(content, str) else None


def _name(soup: BeautifulSoup) -> str | None:
    site_name = _meta(soup, property="og:site_name")
    if site_name:
        return site_name[:_MAX_NAME]
    if soup.title and soup.title.string:
        first = _TITLE_SEPARATORS.split(soup.title.string.strip())[0].strip()
        return first[:_MAX_NAME] or None
    return None


def parse_profile(html: str) -> tuple[str | None, str | None]:
    soup = BeautifulSoup(html, "html.parser")
    description = _meta(soup, name="description") or _meta(soup, property="og:description")
    return _name(soup), description[:_MAX_DESCRIPTION] if description else None


async def read_company_profile(raw_domain: str, fetcher: SafeFetcher) -> CompanyProfile:
    domain = research_target(raw_domain)
    if domain is None:
        raise AppError("invalid_domain", "Not a public company domain.", status_code=422)
    url = f"https://{domain}/"
    try:
        response = await fetcher.fetch(
            url,
            budget=JobBoardBudget(POLICY),
            accept_content_types=("text/html", "application/xhtml+xml"),
            allowed_hosts=frozenset({domain, f"www.{domain}"}),
        )
    except Exception as exc:  # noqa: BLE001 - any read failure means no profile
        reason = exc.reason.value if isinstance(exc, FetchError) else type(exc).__name__
        raise AppError(
            "company_profile_unavailable",
            "The site could not be read.",
            status_code=404,
            details={"reason": reason},
        ) from None
    if not response.is_success:
        raise AppError(
            "company_profile_unavailable", "The site could not be read.", status_code=404
        )
    name, description = parse_profile(response.body.decode("utf-8", errors="replace"))
    if name is None and description is None:
        raise AppError("company_profile_empty", "The site has no readable name.", status_code=404)
    return CompanyProfile(
        domain=domain,
        name=name,
        description=description,
        site_url=url,
        read_at=datetime.now(UTC),
    )
