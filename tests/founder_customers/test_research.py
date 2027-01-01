"""Step 6: every shortlisted customer's site is read once in code, then one
model call decides for all of them. The network and the model are faked."""

from __future__ import annotations

import httpx
import pytest

from app.domain.llm import LLMProviderError, LLMRateLimitError, LLMStructuredResult
from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.jobs import find_customers as job
from app.pipelines.founder_customers.schemas.customer_search import (
    BriefProduct,
    CustomerSearchBrief,
    FoundCustomer,
    Proof,
)
from app.pipelines.founder_customers.schemas.plan import SearchPlan, TypePlan
from app.pipelines.founder_customers.schemas.verdicts import Verdict, Verdicts
from app.pipelines.founder_customers.steps.companies.leads import NOTHING_KNOWN
from app.pipelines.founder_customers.steps.research import stage as research
from app.pipelines.founder_customers.steps.research.facts import best_lines, stems
from app.pipelines.founder_customers.steps.research.page_text import (
    PageText,
    from_html,
    from_markdown,
    second_page,
)
from app.pipelines.founder_customers.steps.research.prompt import (
    CustomerFacts,
    source_data,
    system_prompt,
)
from app.pipelines.founder_customers.steps.research.rules import (
    about_the_customer,
    copies_product,
    decide,
)
from app.pipelines.founder_customers.steps.research.site_reader import SiteReader
from app.pipelines.founder_customers.steps.research.stage import ResearchStage
from app.services.own_pages import READ_POLICY, OwnPages
from tests.founder_customers.test_plan import BRIEF
from tests.mock_transport import StreamingMockTransport, streaming_response

# One wave, so a test sees exactly the calls it lists; the first wave has its own tests.
POLICY = CustomerSearchPolicy(first_wave=0)
TYPE = "moving-to-containers"
DOCKER = "We run every service on Docker and train each new engineer on it."


def customer(name: str, rank: int = 1, **values) -> FoundCustomer:
    defaults = dict(
        kind="company",
        url=f"https://{name.lower()}.example",
        customer_type=TYPE,
        why="Found by job posts.",
        proof=[],
        found_by=["job_posts"],
    )
    return FoundCustomer(name=name, rank=rank, **{**defaults, **values})


def brief(*kinds: str) -> CustomerSearchBrief:
    return CustomerSearchBrief.model_validate(
        {**BRIEF, "exclude": {"companies": [], "kinds": list(kinds)}}
    )


def page(text: str, url: str = "https://acme.example") -> PageText:
    return PageText(url=url, title="Acme", text=text)


class FakeSites:
    def __init__(self, pages: dict[str, PageText]) -> None:
        self.pages = pages
        self.calls: list[list[str]] = []

    async def read_all(self, urls, *, seconds, on_read=None):
        self.calls.append(list(urls.values()))
        found = {n: [self.pages[url]] for n, url in urls.items() if url in self.pages}
        if on_read is not None:
            for number in urls:
                on_read(number, found.get(number, []))
        return found

    def usage(self):
        return {}


class FakeModel:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    async def generate_structured(self, *, system_prompt, source_data, schema):
        self.asked.append(source_data)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return LLMStructuredResult(Verdicts(customers=answer), "fake", "fake", 1, 1, 1)


async def run(customers, model, sites=None, the_brief=None, policy=POLICY) -> SearchState:
    state = SearchState(brief=the_brief or brief("giants"), customers=list(customers))
    await ResearchStage(sites or FakeSites({}), model, policy).run(state)
    return state


# --- the stage ---------------------------------------------------------------------------


async def test_one_model_call_decides_for_every_customer():
    customers = [customer("Acme", 1), customer("Globex", 2), customer("Initech", 3)]
    sites = FakeSites({"https://acme.example": page(DOCKER)})
    model = FakeModel(
        [
            Verdict(number=1, keep=True, fit="strong", why="It trains engineers.", quote=DOCKER),
            Verdict(number=2, keep=False, reason="not_a_fit"),
            Verdict(number=3, size="giant", keep=True),
        ]
    )

    state = await run(customers, model, sites)

    assert len(model.asked) == 1 and len(sites.calls) == 1
    assert all(f"CUSTOMER {n} " in model.asked[0] for n in (1, 2, 3))
    assert DOCKER in model.asked[0]
    [kept] = state.customers
    assert kept.name == "Acme"
    assert kept.why == "It trains engineers. Found by job posts."
    assert (kept.proof[0].quote, kept.proof[0].url) == (DOCKER, "https://acme.example")
    assert dict(state.removed) == {"not_a_fit": 1, "giants": 1}


async def test_a_failed_model_keeps_the_list_and_says_so():
    state = await run([customer("Acme")], FakeModel(LLMProviderError("down")))

    assert [(c.name, c.checked) for c in state.customers] == [("Acme", False)]
    assert state.notes == [research.NOT_CHECKED_NOTE]


async def test_without_a_model_no_site_is_read():
    sites = FakeSites({})
    state = await run([customer("Acme")], None, sites)

    assert sites.calls == [] and len(state.customers) == 1
    assert state.notes == [research.NOT_CHECKED_NOTE]


async def test_a_rate_limit_is_waited_out_once(monkeypatch):
    policy = CustomerSearchPolicy(rate_limit_wait_seconds=0)
    model = FakeModel(LLMRateLimitError("slow down"), [Verdict(number=1, keep=True)])

    state = await run([customer("Acme")], model, policy=policy)

    assert len(model.asked) == 2 and state.notes == []


async def test_no_customers_spends_nothing():
    model, sites = FakeModel(), FakeSites({})
    await run([], model, sites)
    assert model.asked == [] and sites.calls == []


async def test_at_most_twenty_of_a_kind_are_shown_and_kinds_take_turns():
    customers = [customer(f"C{i}", i) for i in range(1, 26)]
    customers.append(customer("Group", 1, kind="community", customer_type="devops-communities"))
    model = FakeModel([Verdict(number=n, keep=True) for n in range(1, 27)])

    state = await run(customers, model)

    assert len(state.customers) == 21
    assert [c.name for c in state.customers[:3]] == ["C1", "Group", "C2"]
    assert [c.rank for c in state.customers] == list(range(1, 22))


def full_site(count: int):
    text = "\n".join(f"Line {i} about Docker containers and our platform team." for i in range(60))
    customers = [customer(f"Company{i}", i) for i in range(1, count + 1)]
    return customers, FakeSites({c.url: page(text, c.url) for c in customers})


async def test_sixty_customers_with_full_pages_fit_in_one_call():
    customers, sites = full_site(60)
    model = FakeModel([Verdict(number=n, keep=True) for n in range(1, 61)])

    state = await run(customers, model, sites)

    assert len(model.asked) == 1 and "CUSTOMER 60 " in model.asked[0]
    assert len(model.asked[0].encode()) < POLICY.decide_max_input
    assert state.usage["customers_checked"] == 60 and state.notes == []


async def test_sixty_one_customers_make_two_calls_split_evenly():
    customers, sites = full_site(61)
    model = FakeModel(
        [Verdict(number=n, keep=True) for n in range(1, 32)],
        [Verdict(number=n, keep=True) for n in range(32, 62)],
    )

    state = await run(customers, model, sites)

    assert len(model.asked) == 2
    assert "CUSTOMER 31 " in model.asked[0] and "CUSTOMER 32 " not in model.asked[0]
    assert "CUSTOMER 32 " in model.asked[1]
    assert state.usage["customers_checked"] == 61 and state.notes == []


async def test_when_one_of_two_calls_fails_only_its_customers_are_not_checked():
    customers, sites = full_site(61)
    model = FakeModel(
        [Verdict(number=n, keep=n % 2 == 0, reason="not_a_fit") for n in range(1, 32)],
        LLMProviderError("down"),
    )

    state = await run(
        customers,
        model,
        sites,
        policy=CustomerSearchPolicy(max_customers_per_kind=100, first_wave=0),
    )

    names = [c.name for c in state.customers]
    assert {f"Company{n}" for n in range(32, 62)} <= set(names)
    assert state.usage["customers_checked"] == 31
    assert state.usage["customers_not_checked"] == 30 and state.notes == []
    assert {c.name for c in state.customers if not c.checked} == {
        f"Company{n}" for n in range(32, 62)
    }


async def test_a_domain_name_becomes_the_name_the_site_declares():
    sites = FakeSites(
        {"https://okta.com": PageText("https://okta.com", site_name="Okta", text=DOCKER)}
    )
    found = customer("okta.com", url="https://okta.com")

    state = await run([found], FakeModel([Verdict(number=1, keep=True)]), sites)

    assert state.customers[0].name == "Okta"


async def test_a_title_gives_the_name_when_the_site_declares_none():
    title = "Secure identity for everyone | Okta"
    sites = FakeSites({"https://okta.com": PageText("https://okta.com", title=title, text=DOCKER)})
    found = customer("okta.com", url="https://okta.com")

    state = await run([found], FakeModel([Verdict(number=1, keep=True)]), sites)

    assert state.customers[0].name == "Okta"


# --- the rules -----------------------------------------------------------------------------


def verdict_on(
    verdict: Verdict | None, found: FoundCustomer | None = None, *, excluded=(), lines=(DOCKER,)
):
    facts = CustomerFacts(1, found or customer("Acme"), tuple(lines))
    return decide(
        [facts],
        [verdict] if verdict else [],
        pages={1: [page("\n".join(lines))]},
        excluded_kinds=excluded,
        max_quote_chars=300,
        max_proofs=3,
        giant_staff=2_000,
    )


def test_a_made_up_quote_never_becomes_proof():
    made_up = Verdict(
        number=1, keep=True, fit="strong", why="They want it.", quote="We need LabSprint today."
    )
    [kept], _, _ = verdict_on(made_up)
    assert kept.proof == [] and kept.why == "Found by job posts."


def test_a_quote_from_how_it_was_found_backs_the_reason_without_a_second_proof():
    found = customer("Acme", proof=[Proof(quote=DOCKER, url="https://jobs.example/1")])
    verdict = Verdict(number=1, keep=True, why="It trains engineers.", quote=DOCKER)
    [kept], _, _ = verdict_on(verdict, found, lines=())
    assert len(kept.proof) == 1 and kept.why.startswith("It trains engineers.")


@pytest.mark.parametrize("reason", ["giant", "chain", "agency", "government"])
def test_a_kind_is_removed_only_when_the_founder_excluded_it(reason):
    removes = Verdict(number=1, keep=False, reason=reason)
    assert len(verdict_on(removes)[0]) == 1
    word = {"giant": "giants", "chain": "chains", "agency": "agencies"}.get(reason, reason)
    kept, removed, _ = verdict_on(removes, excluded=[word])
    assert kept == [] and removed == {word: 1}


def test_size_removes_a_giant_only_when_giants_are_excluded():
    giant = Verdict(number=1, size="giant", keep=True)
    assert verdict_on(giant)[1] == {}
    assert verdict_on(giant, excluded=["giants"])[1] == {"giants": 1}


def test_a_staff_estimate_also_makes_a_giant():
    big = Verdict(number=1, size="normal", staff=5_000, keep=True)
    assert verdict_on(big, excluded=["giants"])[1] == {"giants": 1}
    small = Verdict(number=1, size="normal", staff=300, keep=True)
    assert verdict_on(small, excluded=["giants"])[1] == {}


def test_a_community_is_never_removed_as_a_competitor():
    group = customer("Docker Lahore", kind="community")
    wrong = Verdict(number=1, keep=False, reason="competitor")
    assert len(verdict_on(wrong, group)[0]) == 1
    off_topic = Verdict(number=1, keep=False, reason="not_a_fit")
    assert verdict_on(off_topic, group)[1] == {"not_a_fit": 1}


def test_a_company_known_only_for_a_technology_goes_unless_its_site_shows_more():
    repo = Proof(quote="Docker images for our build", url="https://github.com/acme/images")
    found = customer("Acme", found_by=["github"], proof=[repo])
    keeps = Verdict(number=1, keep=True, fit="strong", why="It uses Docker.", quote=repo.quote)
    assert verdict_on(keeps, found, lines=())[1] == {"not_a_fit": 1}
    shown = keeps.model_copy(update={"why": "It trains engineers.", "quote": DOCKER})
    assert len(verdict_on(shown, found)[0]) == 1
    also_hiring = customer("Acme", found_by=["github", "job_posts"], proof=[repo])
    assert len(verdict_on(keeps, also_hiring, lines=())[0]) == 1


def test_a_customer_the_model_forgot_stays():
    kept, removed, missing = verdict_on(None)
    assert len(kept) == 1 and not removed and missing == 1


def test_customers_shown_to_fit_come_first():
    facts = [CustomerFacts(n, customer(f"C{n}", n), (DOCKER,)) for n in (1, 2, 3)]
    verdicts = [
        Verdict(number=1, keep=True, fit="possible"),
        Verdict(number=3, keep=True, fit="strong", why="It trains engineers.", quote=DOCKER),
    ]
    kept, _, _ = decide(
        facts,
        verdicts,
        pages={3: [page(DOCKER)]},
        excluded_kinds=(),
        max_quote_chars=300,
        max_proofs=3,
        giant_staff=2_000,
    )
    assert [(c.name, c.rank) for c in kept] == [("C3", 1), ("C1", 2), ("C2", 3)]


# --- what the model is shown -----------------------------------------------------------------


def test_the_lines_that_matter_are_picked_and_kept_in_page_order():
    text = "\n".join(
        [
            "Welcome to our lovely website, please look around.",
            "Founded in 2012, we have 40 employees.",
            "Subscribe to the newsletter for weekly recipes.",
            DOCKER,
        ]
    )
    lines = best_lines([page(text)], stems(["Docker training for engineers"]), max_chars=120)
    assert lines == ["Founded in 2012, we have 40 employees.", DOCKER]


def test_an_unread_site_is_said_to_be_unread():
    data, _ = source_data(brief(), [], [CustomerFacts(1, customer("Acme"))], max_bytes=5000)
    assert "PAGE: not read" in data


def test_the_room_is_shared_so_the_last_customer_is_shown_too():
    facts = [CustomerFacts(n, customer(f"C{n}"), (DOCKER,) * 50) for n in range(1, 11)]
    data, sent = source_data(brief(), [], facts, max_bytes=6000)
    assert len(sent) == 10 and len(data.encode()) <= 6000


# --- reading pages ------------------------------------------------------------------------------

HOME = f"""<html><head><title>Acme</title><meta name="description" content="Labs for teams">
<meta property="og:site_name" content="Acme Inc"><script>var secret = "never text"</script></head>
<body><a href="/pricing">Pricing</a><a href="/about-us">About us</a>
<a href="https://other.example/about">About them</a><p>{DOCKER}</p><p>{"More text. " * 30}</p>
</body></html>"""


def test_html_becomes_text_without_scripts():
    read = from_html(HOME, "https://acme.example")
    assert (read.title, read.description, read.site_name) == ("Acme", "Labs for teams", "Acme Inc")
    assert DOCKER in read.text and "never text" not in read.text


def test_menu_links_stay_separate_words():
    read = from_html("<ul><li><a>Salads</a><a>Pizza</a><span>Wine</span></li></ul>", "u")
    assert read.text == "Salads Pizza Wine"


def test_the_second_page_is_the_sites_own_about_page():
    assert second_page(HOME, "https://acme.example/") == "https://acme.example/about-us"


def test_markdown_loses_links_and_marks():
    read = from_markdown("# Hello\n![logo](x.png) We are [Acme](https://a.example)", "u")
    assert read.text == "Hello\nWe are Acme"


class Site:
    def __init__(self, robots: str = "", pages: dict[str, str] | None = None) -> None:
        self.robots, self.pages, self.paths = robots, pages or {}, []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path == "/robots.txt":
            return streaming_response(
                200, content=self.robots.encode(), headers={"content-type": "text/plain"}
            )
        if path not in self.pages:
            return streaming_response(404, content=b"", headers={"content-type": "text/html"})
        return streaming_response(
            200, content=self.pages[path].encode(), headers={"content-type": "text/html"}
        )


class FakeRendered:
    def __init__(self, markdown: str | None = None) -> None:
        self.markdown, self.urls = markdown, []

    async def read(self, url):
        self.urls.append(url)
        return self.markdown


class MemoryCache:
    def __init__(self) -> None:
        self.held: dict[str, str] = {}

    async def get(self, key):
        return self.held.get(key)

    async def set(self, key, value, ttl_seconds):
        self.held[key] = value


async def read(site: Site, url="https://acme.example", rendered=None, cache=None):
    fetcher = SafeFetcher(READ_POLICY, transport=StreamingMockTransport(site.handle))
    reader = SiteReader(OwnPages(fetcher), rendered, cache)
    try:
        return await reader.read_all({1: url}, seconds=10), reader
    finally:
        await reader.aclose()


async def test_the_home_and_about_pages_are_read():
    site = Site(pages={"": HOME, "/": HOME, "/about-us": f"<p>{'We are ten people. ' * 20}</p>"})
    found, reader = await read(site)
    assert [p.url for p in found[1]] == ["https://acme.example", "https://acme.example/about-us"]
    assert reader.usage()["sites_read"] == 1


async def test_each_site_is_reported_as_it_is_read():
    site = Site(pages={"/": HOME, "": HOME})
    fetcher = SafeFetcher(READ_POLICY, transport=StreamingMockTransport(site.handle))
    reader = SiteReader(OwnPages(fetcher))
    told: dict[int, int] = {}

    def on_read(number, pages):
        told[number] = len(pages)

    try:
        urls = {1: "https://acme.example", 2: "https://acme.example/gone"}
        await reader.read_all(urls, seconds=10, on_read=on_read)
    finally:
        await reader.aclose()

    assert told == {1: 1, 2: 0}


async def test_robots_txt_is_respected_and_olostep_does_not_go_around_it():
    site, rendered = Site(robots="User-agent: *\nDisallow: /", pages={"/": HOME}), FakeRendered("x")
    found, reader = await read(site, rendered=rendered)
    assert found == {} and site.paths == ["/robots.txt"] and rendered.urls == []
    assert reader.usage()["sites_unread"] == 1


async def test_a_page_that_needs_a_browser_is_read_by_olostep():
    site = Site(pages={"/": "<html><body><div id=root></div></body></html>"})
    found, _ = await read(site, rendered=FakeRendered(DOCKER * 5))
    assert DOCKER in found[1][0].text


async def test_a_dead_site_is_never_sent_to_olostep():
    rendered = FakeRendered(DOCKER * 5)
    found, _ = await read(Site(pages={}), rendered=rendered)
    assert found == {} and rendered.urls == []


async def test_a_site_that_fails_in_olostep_does_not_switch_searches_off():
    class Gate:
        def __init__(self):
            self.calls = []

        async def before_call(self):
            self.calls.append("before")

        async def record_failure(self):
            self.calls.append("failure")

    gate = Gate()
    site_gate = job._SiteGate(gate)
    await site_gate.before_call()
    await site_gate.record_failure()
    assert gate.calls == ["before"]


async def test_a_groups_page_on_a_shared_site_is_the_only_one_read():
    site = Site(pages={"/docker-lahore": HOME, "/about-us": HOME})
    found, _ = await read(site, "https://meetup.example/docker-lahore")
    assert len(found[1]) == 1


async def test_a_site_read_today_is_not_read_again():
    site, cache = Site(pages={"/": HOME, "": HOME}), MemoryCache()
    first, _ = await read(site, cache=cache)
    asked = len(site.paths)
    again, _ = await read(site, cache=cache)
    assert again == first and len(site.paths) == asked


async def test_customers_cut_by_the_limit_are_counted():
    customers, sites = full_site(30)
    model = FakeModel([Verdict(number=n, keep=True) for n in range(1, 31)])

    state = await run(customers, model, sites)

    assert len(state.customers) == POLICY.max_customers_per_kind
    assert state.removed["over_the_limit"] == 30 - POLICY.max_customers_per_kind


async def test_nothing_is_counted_when_the_limit_cuts_nothing():
    state = await run([customer("Acme")], FakeModel([Verdict(number=1, keep=True)]))
    assert "over_the_limit" not in state.removed


async def test_the_limit_is_counted_when_the_model_is_down_too():
    customers, sites = full_site(30)

    state = await run(customers, FakeModel(LLMProviderError("down")), sites)

    assert state.removed["over_the_limit"] == 30 - POLICY.max_customers_per_kind


# --- each customer gets its own reason and real proof ------------------------------------

OWN_WORDS = "LabSprint is a microlearning web app: every lesson ends with a Docker lab."


async def test_a_why_that_repeats_the_founders_product_text_is_not_shown():
    found = customer("Acme", why='Mentions "migrate to Kubernetes".')
    sites = FakeSites({"https://acme.example": page(DOCKER)})
    copied = Verdict(number=1, keep=True, fit="strong", why=OWN_WORDS, quote=DOCKER)

    state = await run([found], FakeModel([copied]), sites)

    [kept] = state.customers
    assert kept.why == f'Their site says: "{DOCKER}"'
    assert kept.proof[0].quote == DOCKER


async def test_a_bare_list_of_matched_words_gives_way_to_the_sites_own_description():
    found = customer(
        "Acme", why='Listed as a customer of Rival. Mentions "shopify woocommerce". Raised funding.'
    )
    home = PageText(
        url="https://acme.example",
        title="Acme",
        description="Acme sells handmade furniture through its own online store.",
        text=DOCKER,
    )
    copied = Verdict(number=1, keep=True, why=OWN_WORDS, quote=DOCKER)

    state = await run([found], FakeModel([copied]), FakeSites({home.url: home}))

    assert state.customers[0].why == (
        "Listed as a customer of Rival. Their site says:"
        ' "Acme sells handmade furniture through its own online store." Raised funding.'
    )


async def test_matched_words_stay_when_the_site_says_nothing_more():
    found = customer("Acme", why='Mentions "shopify woocommerce".')
    copied = Verdict(number=1, keep=True, why=OWN_WORDS, quote="")

    state = await run([found], FakeModel([copied]), FakeSites({}))

    assert state.customers[0].why == 'Mentions "shopify woocommerce".'


async def test_the_same_why_on_two_customers_is_not_shown_on_either():
    customers = [customer("Acme", 1), customer("Globex", 2)]
    sites = FakeSites({c.url: page(DOCKER, c.url) for c in customers})
    same = "LabSprint would help them train engineers on containers."
    model = FakeModel(
        [Verdict(number=n, keep=True, why=same, quote=DOCKER) for n in (1, 2)],
    )

    state = await run(customers, model, sites)

    assert [c.why for c in state.customers] == ["Found by job posts.", "Found by job posts."]


async def test_a_copied_why_with_nothing_known_uses_what_the_site_says():
    found = customer("Acme", why=NOTHING_KNOWN)
    sites = FakeSites({"https://acme.example": page(DOCKER)})
    copied = Verdict(number=1, keep=True, why=OWN_WORDS, quote=DOCKER)

    state = await run([found], FakeModel([copied]), sites)

    assert state.customers[0].why == f'Their site says: "{DOCKER}"'


async def test_a_copied_why_with_nothing_known_or_read_leaves_the_reason_empty():
    found = customer("Acme", why=NOTHING_KNOWN, proof=[Proof(quote=DOCKER, url="https://j.ex/1")])
    copied = Verdict(number=1, keep=True, why=OWN_WORDS, quote=DOCKER)

    state = await run([found], FakeModel([copied]), FakeSites({}))

    assert state.customers[0].why == ""


async def test_a_why_about_the_customer_itself_is_kept():
    customers = [customer("Acme", 1), customer("Globex", 2)]
    sites = FakeSites({c.url: page(DOCKER, c.url) for c in customers})
    model = FakeModel(
        [
            Verdict(
                number=1, keep=True, why="Acme trains each new engineer on Docker.", quote=DOCKER
            ),
            Verdict(number=2, keep=True, why="Globex runs every service on Docker.", quote=DOCKER),
        ]
    )

    state = await run(customers, model, sites)

    assert [c.why.split(".")[0] for c in state.customers] == [
        "Acme trains each new engineer on Docker",
        "Globex runs every service on Docker",
    ]


OLOSTEP = BriefProduct(
    name="Olostep",
    one_liner="Web data API for AI agents.",
    description="Scrape, crawl and search the web through one API.",
    category="Web data infrastructure",
    kind="software",
)


@pytest.mark.parametrize(
    "why",
    [
        # Never turned into "Seon reduces chargebacks": nothing read says so.
        "Olostep provides a web data API to help Seon reduce chargebacks and avoid bans.",
        "Olostep provides web data infrastructure API to help Wayve be a driving leader.",
        "Olostep gives Seon fresh web data for its fraud checks.",
        "olostep would help Seon with fraud checks.",
        "A web data API would help Seon have fresher fraud checks.",
        "It helps them keep fraud lists fresh.",
    ],
)
def test_a_why_about_what_the_product_would_do_is_dropped_not_rewritten(why):
    assert about_the_customer(why, "Seon", OLOSTEP) is None


def test_a_why_that_never_names_the_product_is_left_alone():
    why = "Incogni scans the web every week for private info and exposures."
    assert about_the_customer(why, "Incogni", OLOSTEP) == why
    assert about_the_customer("Olostepper runs scrapers.", "Olostepper", OLOSTEP) == (
        "Olostepper runs scrapers."
    )
    helps_others = "Seon helps online businesses fight fraud."
    assert about_the_customer(helps_others, "Seon", OLOSTEP) == helps_others


def test_a_customer_in_the_products_own_field_keeps_its_reason():
    assert not copies_product("They scrape websites for AI agents.", OLOSTEP)
    assert not copies_product("Apify runs a marketplace of web scrapers.", OLOSTEP)


@pytest.mark.parametrize(
    "why",
    [
        "Web data API for AI agents.",
        "They need a web data API for AI agents.",
        "Scrape, crawl and search the web through one API.",
        "Olostep fits them well.",
    ],
)
def test_a_why_that_describes_the_product_is_a_copy(why):
    assert copies_product(why, OLOSTEP)


async def test_a_why_about_the_product_falls_back_to_what_was_found():
    customers = [customer("Acme", 1), customer("Globex", 2, why=NOTHING_KNOWN)]
    sites = FakeSites({c.url: page(DOCKER, c.url) for c in customers})
    model = FakeModel(
        [
            Verdict(
                number=1,
                keep=True,
                why="LabSprint offers labs to help Acme train each new engineer on Docker.",
                quote=DOCKER,
            ),
            Verdict(number=2, keep=True, why="LabSprint suits Globex well.", quote=DOCKER),
        ]
    )

    state = await run(customers, model, sites)

    assert [c.why for c in state.customers] == [
        "Found by job posts.",
        f'Their site says: "{DOCKER}"',
    ]


def test_the_model_is_told_the_why_is_about_the_customer_not_the_product():
    instructions = system_prompt(POLICY)
    assert "The customer is its subject" in instructions
    assert "Never name the PRODUCT" in instructions
    assert "never write what it would help them do" in instructions


def test_the_model_is_told_the_why_is_never_the_products_own_description():
    instructions = system_prompt(POLICY)
    assert "Never repeat the PRODUCT's" in instructions
    assert "never give two customers the same" in instructions


async def test_a_proof_that_is_only_the_company_name_is_dropped():
    found = customer(
        "Replit",
        url="https://replit.com",
        proof=[
            Proof(quote="Replit", url="https://rival.example/customers"),
            Proof(quote="Replit Inc. logo", url="https://rival.example/customers"),
            Proof(quote="Staff Data Engineer", url="https://jobs.example/1"),
        ],
    )

    state = await run([found], FakeModel([Verdict(number=1, keep=True)]))

    assert [p.quote for p in state.customers[0].proof] == ["Staff Data Engineer"]


async def test_name_only_proofs_are_dropped_when_the_model_is_down_too():
    found = customer("Canva", proof=[Proof(quote="Canva", url="https://rival.example/c")])

    state = await run([found], None)

    assert state.customers[0].proof == []


async def test_each_type_is_shown_its_own_planned_buyers_when_the_founder_gave_one_list():
    same = ["CTO", "CEO"]
    data = {
        **BRIEF,
        "customer_types": [{**t, "buyer_titles": same} for t in BRIEF["customer_types"]],
    }
    plan = SearchPlan(
        customer_types=[
            TypePlan(id="moving-to-containers", buyer_titles=["Head of Platform"]),
            TypePlan(id="devops-communities", buyer_titles=["Organizer"]),
            TypePlan(id="training-centers", buyer_titles=["Training Director"]),
        ]
    )
    state = SearchState(
        brief=CustomerSearchBrief.model_validate(data), customers=[customer("Acme")], plan=plan
    )
    model = FakeModel([Verdict(number=1, keep=True)])

    await ResearchStage(FakeSites({}), model, POLICY).run(state)

    assert "buyers: Head of Platform" in model.asked[0]
    assert "buyers: Organizer" in model.asked[0]
    assert "buyers: CTO; CEO" not in model.asked[0]


def test_a_company_whose_site_was_not_read_ranks_after_those_that_were():
    def facts(number: int, name: str, lines: tuple[str, ...]) -> CustomerFacts:
        found = customer(name).model_copy(update={"rank": number})
        return CustomerFacts(number, found, lines)

    kept, _, _ = decide(
        [facts(1, "Unread", ()), facts(2, "Read", (DOCKER,))],
        [Verdict(number=n, keep=True, fit="possible") for n in (1, 2)],
        pages={2: [page(DOCKER)]},
        excluded_kinds=(),
        max_quote_chars=300,
        max_proofs=3,
        giant_staff=2_000,
    )

    assert [c.name for c in kept] == ["Read", "Unread"]


def test_the_staff_estimate_reaches_the_customer_only_for_a_business():
    def kept_staff(kind: str, staff: int) -> int:
        kept, _, _ = verdict_on(
            Verdict(number=1, keep=True, fit="possible", staff=staff),
            customer("Acme", kind=kind),
        )
        return kept[0].staff

    assert kept_staff("company", 40) == 40
    assert kept_staff("company", 0) == 0
    assert kept_staff("community", 40) == 0
