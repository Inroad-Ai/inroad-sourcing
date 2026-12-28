"""Pure tests for the per-part count rules: known start year and new companies."""

from __future__ import annotations

from app.pipelines.industry_explore.schemas.package import Company
from app.pipelines.industry_explore.steps.count import rules


def _company(year: int | None) -> Company:
    return Company(domain="x.example", name="X", quote="", founded_year=year)


def test_known_year_counts_only_companies_with_a_year() -> None:
    companies = [_company(2025), _company(None), _company(2010)]
    assert rules.known_year(companies) == 2


def test_started_recent_is_this_year_and_last_year() -> None:
    companies = [_company(2026), _company(2025), _company(2024), _company(None)]
    assert rules.started_recent(companies, this_year=2026) == 2


def test_counts_are_zero_without_companies() -> None:
    assert rules.known_year([]) == 0
    assert rules.started_recent([], this_year=2026) == 0
