"""Pure tests for core/facts.py: parsing register values and picking the
latest funding round. No database."""

from __future__ import annotations

from datetime import date

from app.pipelines.industry_explore.core import facts


def test_parse_year_accepts_int_and_digit_string() -> None:
    assert facts.parse_year(2020, this_year=2026) == 2020
    assert facts.parse_year("2019", this_year=2026) == 2019


def test_parse_year_rejects_junk_future_and_bool() -> None:
    assert facts.parse_year("soon", this_year=2026) is None
    assert facts.parse_year(2099, this_year=2026) is None
    assert facts.parse_year(1700, this_year=2026) is None
    assert facts.parse_year(True, this_year=2026) is None
    assert facts.parse_year(None, this_year=2026) is None


def test_year_of_prefers_founded_year_then_reads_a_date() -> None:
    assert facts.year_of({"founded_on": "2021-05-10"}, this_year=2026) == 2021
    assert (
        facts.year_of({"founded_year": "2018", "founded_on": "2021-05-10"}, this_year=2026) == 2018
    )
    assert facts.year_of({"founded_on": "nope"}, this_year=2026) is None
    assert facts.year_of({}, this_year=2026) is None


def test_parse_team_size() -> None:
    assert facts.parse_team_size(12) == 12
    assert facts.parse_team_size("5") == 5
    assert facts.parse_team_size(0) is None
    assert facts.parse_team_size("") is None
    assert facts.parse_team_size(True) is None


def test_company_facts_takes_first_non_null_newest_first() -> None:
    rows = [
        facts.RawLead(raw_data={"team_size": 40}, country="   "),
        facts.RawLead(raw_data={"founded_year": "2020", "team_size": 10}, country="Pakistan"),
    ]
    got = facts.company_facts(rows, this_year=2026)
    assert got.founded_year == 2020  # only the older row carries it
    assert got.team_size == 40  # the newest row wins
    assert got.country == "Pakistan"  # the whitespace-only newer country is skipped


def test_company_facts_all_missing_is_empty() -> None:
    got = facts.company_facts([facts.RawLead(raw_data={}, country="")], this_year=2026)
    assert got == facts.CompanyFacts()


def test_latest_funding_single_round_is_first() -> None:
    got = facts.latest_funding([facts.RoundFact(date(2026, 7, 1), 2_000_000, "seed")])
    assert got is not None
    assert got.is_first is True
    assert got.announced_on == date(2026, 7, 1)
    assert got.amount_usd == 2_000_000


def test_latest_funding_picks_newest_and_marks_not_first() -> None:
    rounds = [
        facts.RoundFact(date(2026, 5, 1), 9_000_000, "a"),
        facts.RoundFact(date(2025, 1, 1), 1_000_000, "seed"),
    ]
    got = facts.latest_funding(rounds)
    assert got is not None
    assert got.is_first is False
    assert got.amount_usd == 9_000_000


def test_latest_funding_none_without_rounds() -> None:
    assert facts.latest_funding([]) is None
