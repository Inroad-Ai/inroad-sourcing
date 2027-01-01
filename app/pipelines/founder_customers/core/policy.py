"""Constants and error codes for a customer search: the founder journey's
"find competitors, then customers" run (app/pipelines/founder_customers/)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

CUSTOMER_SEARCH_JOB_NAME = "find_customers"
CUSTOMER_SEARCH_MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class CustomerSearchPolicy:
    # The whole run, every stage included. Room for web searches, page reads
    # and model calls once the stages exist.
    deadline_seconds: float = 600.0
    # Model requests for the whole search, every retry included: the plan,
    # competitors, their investors, reading customer leads, and room for retries.
    max_llm_calls: int = 11
    # Of those, the last ones only the final check may use. Without them, a
    # provider that keeps answering "busy" lets earlier retries spend it all,
    # and customers are saved unchecked.
    reserved_decide_calls: int = 4
    # Olostep searches for the whole search: 4 for competitors, 3 for
    # companies (max_customer_web_searches), 4 for groups and people, and 3 for
    # local places the map did not give (max_place_web_searches).
    max_olostep_calls: int = 14
    # Olostep page reads (1 credit each): only to fill a gap, a competitor's
    # page our fetcher read but that had no customers link or too few names.
    max_page_reads: int = 10
    # Olostep searches for a competitor whose customers page we could not
    # find, and for a company's missing website. Each has its own budget so it
    # can never spend what the main searches need.
    max_customer_page_searches: int = 5
    max_website_searches: int = 12
    # Company discovery's own Olostep budget, kept apart so it can't spend
    # what the other searches need.
    max_discovery_calls: int = 6
    discovery_seconds: float = 170.0
    # Plan limits: each search phrase or keyword is one later search, so
    # these bound what the plan can make later stages spend.
    max_competitor_queries: int = 4
    max_need_phrases: int = 6
    max_company_words: int = 4
    max_hiring_roles: int = 4  # company discovery takes at most 4 roles
    max_tech_terms: int = 4
    max_buyer_titles: int = 4
    max_place_categories: int = 4
    max_web_queries: int = 4
    max_term_chars: int = 80
    # Competitors: the websites the model chooses from, and how many it keeps.
    max_competitor_sites: int = 20
    # Names the planner is told to look past when the founder asks for more.
    max_known_names: int = 30
    max_competitors: int = 10
    max_about_chars: int = 160
    # Investors: one funding news search for each of the top competitors, with
    # its own Olostep budget, then one model call reads every result at once.
    max_investor_competitors: int = 6
    max_investor_results: int = 5  # news results read per competitor
    max_investor_snippet_chars: int = 300
    max_investors: int = 15
    # The investor call reads up to 30 news results at once, more than the
    # shared default input limit holds; results past this are not sent.
    investor_max_input: int = 20_000  # bytes, about 5,500 tokens
    # What the model reads of each result. 20 results must fit the provider's
    # input limit (LLM_MAX_INPUT_TOKENS, counted as bytes) with the prompt.
    max_title_chars: int = 100
    max_snippet_chars: int = 160
    # Customer candidates. Searches per source, then what is kept.
    max_customer_web_searches: int = 3
    max_customer_page_competitors: int = 5
    # Fewer names than this on a customers page means the page needs a browser.
    min_page_names: int = 3
    max_names_per_page: int = 40
    max_github_searches: int = 3
    max_discovery_candidates: int = 10
    max_leads_per_search: int = 15  # rows read per phrase from our own data
    max_lead_results: int = 20  # web results the model reads
    max_candidates: int = 60  # the one list, every company researched in step 6
    # One search may fill at most this many of those places, so a big source
    # cannot push the others out. Unused places go to the best of the rest.
    max_per_search: int = 20
    max_found_with: int = 5  # sources and queries kept for each customer
    # Of those, how many may be known only from a competitor's customer page.
    # Such pages show off famous names, which step 6 mostly removes as giants.
    max_customer_page_candidates: int = 10
    max_proofs: int = 3
    max_quote_chars: int = 300
    funding_window_days: int = 365
    # When the provider says "too many requests" (Groq's free plan counts
    # tokens per minute), the lead-reading call waits this long, then tries
    # once more.
    rate_limit_wait_seconds: float = 20.0
    github_active_days: int = 180
    # Local places, copied from Overture Maps once per city.
    max_place_cities: int = 2
    max_places: int = 30
    max_place_web_searches: int = 3  # only when the map gives none
    max_trade_companies: int = 40  # companies of a trade, before their sites are read
    place_copy_days: int = 60  # Overture publishes a release every month
    # The first search in a big city reads for a minute or two; later ones
    # read our own copy.
    places_seconds: float = 300.0
    # With some of the kinds already saved, a founder shouldn't wait for the rest.
    places_top_up_seconds: float = 60.0
    # Groups and people, read from web results by one model call.
    max_group_searches: int = 4
    max_group_results: int = 24
    max_groups: int = 20
    # Reading the pages that name a company without its website, for a link to it.
    website_seconds: float = 20.0
    # Research and decide (step 6). Every shortlisted customer's site is read
    # once with no model, then one model call sees them all together, so that
    # one call gets its own, larger limits.
    research_seconds: float = 90.0
    # The people on each customer's site, collected while the sites are read:
    # this many companies at once, this long for all of them.
    people_at_once: int = 8
    people_seconds: float = 100.0
    max_staff_per_customer: int = 8  # people the model may choose between
    people_read_limit: int = 50  # people read back per company
    # One model call decides this many customers; more are split evenly
    # into two calls that run at the same time.
    decide_batch: int = 60
    # The same, when the founder has rules to answer with a quote each. With a
    # first wave that is three calls at most, inside reserved_decide_calls.
    decide_batch_with_rules: int = 40
    # The best this many customers are read and decided first, and shown while
    # the rest are read, so the founder sees checked customers sooner. As many
    # as people_at_once, so their people are read in one round. Used only when
    # the rest still fit one call: never more than two calls, as above. 0 is off.
    first_wave: int = 8
    # While sources are still searching, this many of their finds are shown,
    # marked as being checked (core/early.py). 0 is off.
    early_list_size: int = 10
    # A slow site does not hold up the first wave: after this long it is made
    # of the best customers already read, and the slow ones are read on and
    # decided with the rest. Never fewer than this many, so the call is worth it.
    first_wave_read_seconds: float = 8.0
    first_wave_min: int = 3
    max_rendered_reads: int = 25  # Olostep, for pages our fetcher can't read
    max_chars_per_customer: int = 900
    decide_max_input: int = 90_000  # bytes, about 25,000 tokens
    # The plan prompt and schema with 6 customer types pass the shared
    # LLM_MAX_INPUT_TOKENS (8192, counted as bytes), so the planner has its own.
    plan_max_input: int = 24_000  # bytes, about 6,500 tokens
    decide_max_output: int = 16_384
    giant_staff: int = 2_000  # from here on a company is a giant
    max_customers_per_kind: int = 20  # what the founder sees
    # A repeat search for an unchanged product reuses the competitors of one
    # finished at most this long ago (core/reuse.py). Short, so a bad list
    # does not stick: the next day's search looks again.
    reuse_competitors_days: int = 1


DEFAULT_CUSTOMER_SEARCH_POLICY = CustomerSearchPolicy()


class CustomerSearchErrorCode(StrEnum):
    SEARCH_DISABLED = "search_disabled"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    ABANDONED = "abandoned"
    DISPATCH_FAILED = "dispatch_failed"
    DISPATCH_LOST = "dispatch_lost"
    UNEXPECTED_ERROR = "unexpected_error"
    STOPPED = "stopped"


CUSTOMER_SEARCH_ERROR_MESSAGES = {
    CustomerSearchErrorCode.SEARCH_DISABLED: "Customer search is turned off.",
    CustomerSearchErrorCode.DEADLINE_EXCEEDED: "The search did not finish in time.",
    CustomerSearchErrorCode.ABANDONED: "The search was interrupted too many times.",
    CustomerSearchErrorCode.DISPATCH_FAILED: "The search could not be queued.",
    CustomerSearchErrorCode.DISPATCH_LOST: "The search was queued but never started.",
    CustomerSearchErrorCode.UNEXPECTED_ERROR: "The search failed unexpectedly.",
    CustomerSearchErrorCode.STOPPED: "The search was stopped.",
}


def customer_search_job_id(search_id: object, attempt: int) -> str:
    return f"customer-search:{search_id}:{attempt}"


# Reading the founder's own website to fill the Your product page.
PRODUCT_READ_JOB_NAME = "read_product"
PRODUCT_READ_MAX_ATTEMPTS = 2


def product_read_job_id(read_id: object, attempt: int) -> str:
    return f"product-read:{read_id}:{attempt}"
