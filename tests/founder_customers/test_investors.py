"""Customer search: who funded the founder's competitors. Funding news results,
the rules that keep only investors the results really name, our own portfolio
lists, and how the stage runs. Fake search, model and portfolio lists."""

from __future__ import annotations

from app.core.settings import settings
from app.domain.llm import LLMRateLimitError
from app.domain.olostep import SearchHit
from app.pipelines.founder_customers.core.runner import result_to_dict
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.core.steps import default_stages
from app.pipelines.founder_customers.schemas.customer_search import (
    FoundCompetitor,
    InvestorBacking,
)
from app.pipelines.founder_customers.schemas.investors import InvestorPick, InvestorPicks
from app.pipelines.founder_customers.shared.model_calls import data_room
from app.pipelines.founder_customers.steps.investors import prompt as investor_prompt
from app.pipelines.founder_customers.steps.investors.results import (
    NewsResult,
    news_query,
    news_results,
)
from app.pipelines.founder_customers.steps.investors.rules import (
    backings_from_picks,
    merge_investors,
)
from app.pipelines.founder_customers.steps.investors.stage import (
    NONE_FOUND_NOTE,
    InvestorStage,
)
from tests.founder_customers.test_competitors import POLICY, FakeModel, FakeOlostep, brief, web

KILLERCODA = FoundCompetitor(
    name="Killercoda", website="https://killercoda.com", about="Docker scenarios."
)
KODEKLOUD = FoundCompetitor(
    name="KodeKloud", website="https://kodekloud.com", about="DevOps courses with labs."
)

HITS = {
    news_query(KILLERCODA): [
        SearchHit(
            "https://news.example/killercoda-seed",
            "Killercoda raises $3M seed",
            "Killercoda raised a $3M seed round led by Northwind Ventures, with Bluefield joining.",
        ),
        SearchHit("https://news.example/other", "Docker news", "Nothing about it here."),
    ],
    news_query(KODEKLOUD): [
        SearchHit(
            "https://news.example/kodekloud-a",
            "KodeKloud Series A",
            "KodeKloud closed a Series A led by Northwind Ventures.",
        ),
    ],
}

PICKS = {
    "investors": [
        {
            "result": 1,
            "investor": "Northwind Ventures",
            "round": "Seed $3M",
            "quote": "seed round led by Northwind Ventures",
        },
        {"result": 1, "investor": "Bluefield", "round": None, "quote": "with Bluefield joining"},
        {
            "result": 2,
            "investor": "Northwind Ventures",
            "round": "Series A",
            "quote": "Series A led by Northwind Ventures",
        },
    ]
}


class FakePortfolios:
    def __init__(self, listed: dict[str, list[tuple[str, str]]] | Exception) -> None:
        self.listed_for = listed
        self.asked: list[list[str]] = []

    async def listed(self, domains):
        self.asked.append(list(domains))
        if isinstance(self.listed_for, Exception):
            raise self.listed_for
        return {d: v for d, v in self.listed_for.items() if d in domains}


async def run_stage(search, model, portfolios=None, competitors=(KILLERCODA, KODEKLOUD)):
    state = SearchState(brief=brief(), competitors=list(competitors))
    await InvestorStage(search, model, portfolios, POLICY).run(state)
    return state


def results():
    return news_results(
        [KILLERCODA, KODEKLOUD],
        list(HITS.values()),
        per_competitor=POLICY.max_investor_results,
        snippet_chars=POLICY.max_investor_snippet_chars,
    )


def pick(**changes) -> InvestorPick:
    return InvestorPick.model_validate({**PICKS["investors"][0], **changes})


# --- which news results are read ---------------------------------------------------------


def test_only_results_about_the_competitor_are_read_numbered_together():
    found = results()

    assert [(r.competitor.name, r.url) for r in found] == [
        ("Killercoda", "https://news.example/killercoda-seed"),
        ("KodeKloud", "https://news.example/kodekloud-a"),
    ]


def test_a_result_on_the_competitors_own_site_counts_even_without_its_name():
    hits = [[SearchHit("https://killercoda.com/blog/funding", "We raised", "Thanks to all.")]]

    found = news_results([KILLERCODA], hits, per_competitor=5, snippet_chars=300)

    assert [r.url for r in found] == ["https://killercoda.com/blog/funding"]


def test_each_competitor_gives_at_most_its_share_of_results():
    hits = [[SearchHit(f"https://n.example/{i}", "Killercoda", "funding") for i in range(9)]]

    found = news_results([KILLERCODA], hits, per_competitor=3, snippet_chars=300)

    assert len(found) == 3


def test_competitors_take_turns_so_a_cut_keeps_each_ones_best_result():
    hits = [
        [SearchHit(f"https://a.example/{i}", "Killercoda raises", "funding") for i in range(3)],
        [SearchHit(f"https://b.example/{i}", "KodeKloud raises", "funding") for i in range(3)],
    ]

    found = news_results([KILLERCODA, KODEKLOUD], hits, per_competitor=3, snippet_chars=300)

    assert [r.url for r in found[:2]] == ["https://a.example/0", "https://b.example/0"]


def full_results():
    """The most the stage can send: every competitor with its full share of
    long, different results."""
    competitors = [
        FoundCompetitor(name=f"Rival {c}", website=f"https://rival{c}.example", about="x")
        for c in range(POLICY.max_investor_competitors)
    ]
    hits = [
        [
            SearchHit(f"https://n{c}.example/{r}", f"Rival {c} " + "T" * 400, "S" * 2000)
            for r in range(POLICY.max_investor_results)
        ]
        for c in range(POLICY.max_investor_competitors)
    ]
    return news_results(
        competitors,
        hits,
        per_competitor=POLICY.max_investor_results,
        snippet_chars=POLICY.max_investor_snippet_chars,
    )


def room(max_input: int) -> int:
    return data_room(investor_prompt.SYSTEM_PROMPT, InvestorPicks, max_input=max_input)


def test_every_result_fits_the_investor_calls_own_input_limit():
    results = full_results()
    assert len(results) == POLICY.max_investor_competitors * POLICY.max_investor_results

    _, sent = investor_prompt.source_data(
        results, title_chars=POLICY.max_title_chars, max_bytes=room(POLICY.investor_max_input)
    )

    assert sent == results


def test_a_smaller_limit_sends_fewer_results_and_never_fails():
    results = full_results()

    data, sent = investor_prompt.source_data(
        results, title_chars=POLICY.max_title_chars, max_bytes=room(settings.llm_max_input_tokens)
    )

    assert 0 < len(sent) < len(results)
    assert len(data.encode()) <= room(settings.llm_max_input_tokens)
    # Each competitor's best result is in before anyone's second one.
    assert {r.competitor.name for r in sent} == {r.competitor.name for r in results}


# --- which picks are kept ----------------------------------------------------------------


def test_a_pick_whose_quote_is_in_the_result_and_names_the_investor_is_kept():
    [(name, kind, backing)] = backings_from_picks([pick()], results(), own_name="LabSprint")

    assert (name, kind) == ("Northwind Ventures", "firm")
    assert backing.competitor == "Killercoda"
    assert backing.url == "https://news.example/killercoda-seed"
    assert backing.round == "Seed $3M"
    assert backing.source == "news"


def test_a_quote_the_result_does_not_contain_is_dropped():
    made_up = pick(quote="seed round led by Northwind Ventures and Sequoia")

    assert backings_from_picks([made_up], results(), own_name="LabSprint") == []


def test_an_investor_the_quote_does_not_name_is_dropped():
    other = pick(investor="Sequoia")

    assert backings_from_picks([other], results(), own_name="LabSprint") == []


def test_words_that_name_no_one_and_bad_result_numbers_are_dropped():
    picks = [
        pick(investor="investors", quote="led by Northwind Ventures"),
        pick(result=9),
        pick(result=0),
    ]

    assert backings_from_picks(picks, results(), own_name="LabSprint") == []


def test_the_competitor_itself_is_never_its_own_investor():
    itself = pick(investor="Killercoda", quote="Killercoda raised a $3M seed round")

    assert backings_from_picks([itself], results(), own_name="LabSprint") == []


def one_result(title: str, snippet: str, competitor=KILLERCODA) -> list[NewsResult]:
    return [NewsResult(competitor, "https://news.example/r", title, snippet)]


def test_a_name_cut_short_is_kept_in_full_as_the_news_writes_it():
    found = one_result("Mailgun raises growth round", "Investment was led by Turn/River Capital.")
    short = pick(result=1, investor="Turn", quote="Investment was led by Turn")

    [(name, _, _)] = backings_from_picks([short], found, own_name="LabSprint")

    assert name == "Turn/River Capital"


def test_a_full_name_is_not_stretched_over_the_next_words():
    found = one_result("Seed news", "Led by Northwind Ventures Announces Expansion")
    [(name, _, _)] = backings_from_picks(
        [pick(result=1, quote="Led by Northwind Ventures")], found, own_name="LabSprint"
    )

    assert name == "Northwind Ventures"


def test_lenders_in_a_loan_are_never_investors():
    loan = one_result(
        "Killercoda closes $50M credit facility",
        "J.P. Morgan (lead arranger), Capital One and Citi joined the facility.",
    )
    picks = [
        pick(result=1, investor="Capital One", quote="Capital One"),
        pick(result=1, investor="Citi", money="equity", quote="Citi"),
    ]

    assert backings_from_picks(picks, loan, own_name="LabSprint") == []


def test_a_pick_the_model_marks_as_debt_is_dropped_even_in_round_news():
    assert backings_from_picks([pick(money="debt")], results(), own_name="LabSprint") == []


def test_a_round_that_mentions_a_loan_too_keeps_its_investors():
    both = one_result(
        "Killercoda raises Series A",
        "A Series A led by Northwind Ventures, plus a loan from a bank.",
    )
    kept = backings_from_picks(
        [pick(result=1, quote="Series A led by Northwind Ventures")], both, own_name="LabSprint"
    )

    assert [name for name, _, _ in kept] == ["Northwind Ventures"]


def test_a_person_investing_is_an_angel():
    found = one_result("Telnyx seed", "Angel Ana Example also joined the round.")
    angel = pick(result=1, investor="Ana Example", kind="person", quote="Angel Ana Example")

    [(_, kind, _)] = backings_from_picks([angel], found, own_name="LabSprint")

    assert kind == "angel"


def test_a_firm_on_any_backing_makes_the_investor_a_firm():
    [investor] = merge_investors(
        [("Northwind", "angel", news("Killercoda")), ("Northwind", "firm", news("KodeKloud"))],
        limit=15,
    )

    assert investor.kind == "firm"


# --- one list of investors ---------------------------------------------------------------


def news(competitor: str, url: str = "https://n.example/1") -> InvestorBacking:
    return InvestorBacking(competitor=competitor, source="news", url=url, quote="q")


def test_one_investor_per_name_most_competitors_backed_first():
    merged = merge_investors(
        [
            ("Bluefield", "firm", news("Killercoda")),
            ("Northwind Ventures", "firm", news("Killercoda")),
            ("northwind ventures.", "firm", news("KodeKloud")),
        ],
        limit=15,
    )

    assert [(i.name, [b.competitor for b in i.backs]) for i in merged] == [
        ("Northwind Ventures", ["Killercoda", "KodeKloud"]),
        ("Bluefield", ["Killercoda"]),
    ]


def test_a_portfolio_page_is_kept_over_news_for_the_same_competitor():
    portfolio = InvestorBacking(
        competitor="Killercoda", source="portfolio", url="https://vc.example/portfolio"
    )

    [investor] = merge_investors(
        [("Northwind", "firm", news("Killercoda")), ("Northwind", "firm", portfolio)], limit=15
    )

    assert investor.backs == [portfolio]


def test_the_list_is_cut_to_the_limit():
    merged = merge_investors(
        [(f"Fund {i}", "firm", news("Killercoda")) for i in range(30)], limit=15
    )

    assert len(merged) == 15


# --- the stage ---------------------------------------------------------------------------


async def test_investors_come_from_news_and_our_own_portfolio_lists():
    model = FakeModel(PICKS)
    portfolios = FakePortfolios(
        {"kodekloud.com": [("Seedcamp", "https://seedcamp.com/our-companies/")]}
    )

    state = await run_stage(web(FakeOlostep(HITS)), model, portfolios)

    assert [(i.name, [b.competitor for b in i.backs]) for i in state.investors] == [
        ("Northwind Ventures", ["Killercoda", "KodeKloud"]),
        # A tie: the investor whose own portfolio page lists the competitor first.
        ("Seedcamp", ["KodeKloud"]),
        ("Bluefield", ["Killercoda"]),
    ]
    assert portfolios.asked == [["killercoda.com", "kodekloud.com"]]
    assert len(model.sent) == 1
    assert state.notes == []


async def test_one_news_search_per_top_competitor():
    olostep = FakeOlostep(HITS)
    many = [
        FoundCompetitor(name=f"Rival {i}", website=f"https://rival{i}.example", about="x")
        for i in range(9)
    ]

    await run_stage(web(olostep), FakeModel(PICKS), competitors=many)

    assert len(olostep.queries) == POLICY.max_investor_competitors


async def test_no_competitors_means_no_search_and_no_note():
    olostep = FakeOlostep(HITS)

    state = await run_stage(web(olostep), FakeModel(PICKS), competitors=())

    assert olostep.queries == []
    assert state.investors == []
    assert state.notes == []


async def test_a_failed_model_still_keeps_the_portfolio_investors():
    portfolios = FakePortfolios({"killercoda.com": [("Antler", "https://antler.co/portfolio")]})

    state = await run_stage(
        web(FakeOlostep(HITS)), FakeModel(LLMRateLimitError("busy")), portfolios
    )

    assert [i.name for i in state.investors] == ["Antler"]


async def test_failed_portfolio_lists_still_keep_the_news_investors():
    state = await run_stage(
        web(FakeOlostep(HITS)), FakeModel(PICKS), FakePortfolios(RuntimeError("db down"))
    )

    assert [i.name for i in state.investors] == ["Northwind Ventures", "Bluefield"]


async def test_nothing_found_says_so():
    state = await run_stage(web(FakeOlostep({})), FakeModel(PICKS))

    assert state.investors == []
    assert state.notes == [NONE_FOUND_NOTE]


def test_the_search_runs_the_investor_stage_with_the_customer_searches():
    [_plan, _competitors, gather, *_rest] = default_stages(llm=None, search=None, policy=POLICY)

    assert "investors" in [stage.name for stage in gather._stages]


def test_the_stored_result_carries_the_investors():
    state = SearchState(brief=brief())

    assert result_to_dict(state)["investors"] == []
