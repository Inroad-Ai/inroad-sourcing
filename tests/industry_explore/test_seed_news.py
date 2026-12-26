"""News found by searching for an industry: kind, date and company by rules."""

from __future__ import annotations

from datetime import date

from app.domain.olostep import SearchHit
from app.pipelines.industry_explore.steps.seed import news

TODAY = date(2026, 12, 20)
COMPANIES = {"amalgamatedsugar.com": "Amalgamated Sugar", "absugar.com": "ABF Sugar"}


def test_kind_follows_the_headline_before_the_search():
    assert news.kind_of("Amalgamated Sugar raises $40M Series B", "launch") == "funding"
    assert news.kind_of("ABF Sugar unveils a new low-calorie syrup", "funding") == "launch"
    assert news.kind_of("Sugar mill news roundup", "hiring") == "hiring"


def test_a_stated_date_is_used_and_a_future_one_is_not():
    assert news.stated_date("Dec 3, 2026 — ABF Sugar raised", TODAY) == date(2026, 12, 3)
    assert news.stated_date("3 December 2026: deal closed", TODAY) == date(2026, 12, 3)
    assert news.stated_date("posted 5 days ago", TODAY) == date(2026, 12, 15)
    assert news.stated_date("Jan 9, 2027 preview", TODAY) is None
    assert news.stated_date("no date here", TODAY) is None


def test_a_result_is_kept_with_its_date_or_today():
    dated = news.hit_from(
        "funding", "q", SearchHit("https://www.reuters.com/x", "ABF Sugar raises", "Dec 1, 2026"),
        TODAY,
    )  # fmt: skip
    assert dated is not None and (dated.host, dated.happened_on, dated.dated) == (
        "reuters.com", date(2026, 12, 1), True,
    )  # fmt: skip
    undated = news.hit_from("launch", "q", SearchHit("https://a.io/n", "New syrup line"), TODAY)
    assert undated is not None and (undated.happened_on, undated.dated) == (TODAY, False)
    assert news.hit_from("launch", "q", SearchHit("https://youtube.com/w", "Video"), TODAY) is None


def test_news_counts_only_when_it_names_a_company_of_the_industry():
    assert news.company_of("Amalgamated Sugar hires 200", None, "news.com", COMPANIES) == (
        "amalgamatedsugar.com"
    )
    assert news.company_of("Plant opens", None, "absugar.com", COMPANIES) == "absugar.com"
    assert news.company_of("Plant opens", "by ABF Sugar today", "x.com", COMPANIES) == (
        "absugar.com"
    )
    assert news.company_of("Sugar prices rise", None, "x.com", COMPANIES) is None


def test_a_headline_names_its_company():
    assert news.subject("Furniture firm CasaOne raises Rs 114 cr in series B") == "CasaOne"
    assert news.subject("D2C furniture startup Tylko closes $26M Series C") == "Tylko"
    assert news.subject("MoKo, Kenya's home furniture startup, raises $6.5M") is None
    assert news.subject("Sofa prices fall") is None


def test_searches_ask_for_this_month():
    from app.pipelines.industry_explore.steps.seed.rules import search_queries  # noqa: F401
    from tests.industry_explore.test_seed_rules import TEXTILES

    assert news.news_queries(TEXTILES, TODAY)[0] == (
        "funding", "Textiles and apparel company raises funding December 2026",
    )  # fmt: skip
