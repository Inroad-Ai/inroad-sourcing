"""pydantic-settings config. Nothing else reads os.environ directly."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.service_auth_keys import parse_trusted_issuers
from app.domain.people_suppression import Keyring, SuppressionUnavailableError

_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

# The only OpenAI models sourcing runs. gpt-4o and gpt-4.1 shut down in the
# API on 14 January 2027.
OPENAI_MODELS = frozenset({"gpt-6-luna"})


class PeopleSettingsError(RuntimeError):
    """People settings that must stop the process. Carries no values."""


class Settings(BaseSettings):
    # hide_input_in_errors: a validation error must never echo a secret.
    model_config = SettingsConfigDict(env_file=_ENV_FILE, extra="ignore", hide_input_in_errors=True)

    # development | staging | production
    env: str = "development"
    # DEBUG | INFO | WARNING | ERROR
    log_level: str = "INFO"

    database_url: str = ""
    redis_url: str = "redis://localhost:6379"
    # Its own arq queue, so an intro-api worker on the same Redis never
    # takes a sourcing job (or the reverse). arq's default is refused below.
    arq_queue_name: str = "arq:sourcing"

    # LLM provider config - operational, not policy. See
    # app/domain/extraction.py's ExtractionPolicy for the separate,
    # non-env-driven application-policy limits (max_documents, etc).
    # Which StructuredLLMProvider research extraction uses. Only the chosen
    # provider's key is needed.
    llm_provider: Literal["anthropic", "gemini", "groq", "modelscope", "openai"] = "anthropic"
    # Optional second provider, used only while the first is rate-limited or
    # down (app/llm/failover_provider.py). Needs its own key and model; unset
    # or unusable, research runs on the first alone.
    llm_fallback_provider: Literal["", "anthropic", "gemini", "groq", "modelscope", "openai"] = ""
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-4-5-20251001"
    gemini_api_key: str = ""
    # No default: set it to a model you have confirmed your key can use.
    gemini_model: str = ""
    # Groq and ModelScope, both OpenAI-compatible (app/llm/groq_provider.py,
    # app/llm/modelscope_provider.py). Keys are SecretStr, never logged; no
    # model default, same as GEMINI_MODEL - name one your key can use.
    openai_api_key: SecretStr = SecretStr("")
    # Must be in OPENAI_MODELS. Runs with reasoning off (app/llm/openai_provider.py).
    openai_model: str = "gpt-6-luna"
    groq_api_key: SecretStr = SecretStr("")
    groq_model: str = ""
    modelscope_api_key: SecretStr = SecretStr("")
    modelscope_model: str = ""
    modelscope_base_url: str = "https://api-inference.modelscope.ai/v1"
    # Thinking control, at most one of the two. Unset: the model's default.
    # Gemini 3.x models take a level (minimal/low/medium/high; not every
    # model has every level); 2.5 models take a token budget (0 = off where
    # the model allows it). A model given a control it lacks rejects the
    # request (400, not retried). Thinking tokens count against
    # llm_max_output_tokens and are billed as output.
    gemini_thinking_level: Literal["minimal", "low", "medium", "high"] | None = None
    gemini_thinking_budget: int | None = None
    llm_max_output_tokens: int = 4096
    # Per request; checked before sending (app/llm/gemini_provider.py).
    llm_max_input_tokens: int = 8192
    llm_timeout_seconds: float = 60.0

    # ATS job ingestion. Off by default: it adds outbound requests to
    # third-party ATS APIs and writes job tables, so it is enabled per
    # environment once the provider behavior checks in the PR are done.
    job_ingestion_enabled: bool = False

    # Olostep, the optional second acquisition provider (app/net/olostep.py):
    # rendered fetches and site-restricted searches that fill gaps the
    # first-party crawl left. Off until a separately approved live test; the
    # bounded runner can grant one run a budget without this flag. The key is
    # sourcing's own - never copied from inroad-api automatically.
    olostep_collection_enabled: bool = False
    olostep_api_key: SecretStr = SecretStr("")
    # More Olostep keys, comma separated. A key that runs out of credits is set
    # aside until the next UTC day and the next one is used (app/net/web_access.py).
    olostep_api_keys: SecretStr = SecretStr("")
    olostep_base_url: str = "https://api.olostep.com/v1"
    olostep_timeout_seconds: float = 30.0
    # The other web providers, used after Olostep. Comma-separated keys; a
    # provider with no key is skipped. Firecrawl searches and reads pages,
    # Tavily only searches.
    firecrawl_api_keys: SecretStr = SecretStr("")
    firecrawl_base_url: str = "https://api.firecrawl.dev/v2"
    # Firecrawl's free plan allows about 10 calls a minute.
    firecrawl_min_interval_ms: int = Field(default=6000, ge=0)
    firecrawl_max_calls_per_day: int = Field(default=0, ge=0)
    tavily_api_keys: SecretStr = SecretStr("")
    tavily_base_url: str = "https://api.tavily.com"
    tavily_min_interval_ms: int = Field(default=1000, ge=0)
    tavily_max_calls_per_day: int = Field(default=0, ge=0)
    # TinyFish and Keenable search and read pages. TinyFish's free plan allows
    # 30 searches a minute; Keenable allows 10 requests a second.
    tinyfish_api_keys: SecretStr = SecretStr("")
    tinyfish_search_url: str = "https://api.search.tinyfish.ai"
    tinyfish_fetch_url: str = "https://api.fetch.tinyfish.ai"
    tinyfish_min_interval_ms: int = Field(default=300, ge=0)
    tinyfish_max_calls_per_minute: int = Field(default=30, ge=0)
    tinyfish_max_calls_per_day: int = Field(default=0, ge=0)
    # How long a call queues for TinyFish before the next provider is asked.
    # Shorter than Olostep's: its pause after a 429 can be most of a minute.
    tinyfish_pace_max_wait_seconds: float = Field(default=10.0, gt=0, le=120)
    keenable_api_keys: SecretStr = SecretStr("")
    keenable_base_url: str = "https://api.keenable.ai/v1"
    keenable_min_interval_ms: int = Field(default=100, ge=0)
    keenable_max_calls_per_day: int = Field(default=0, ge=0)
    # On: a page a provider cannot read, or a search it finds nothing for, is
    # put to one more provider. Each such second try is one more call.
    web_fallback_on_no_result: bool = False
    # The order every journey's searches and page reads try the providers in.
    # The next one is used only when one is down, refused or out of keys.
    web_search_providers: list[str] = Field(
        default_factory=lambda: ["tinyfish", "keenable", "olostep", "firecrawl", "tavily"]
    )
    web_read_providers: list[str] = Field(
        default_factory=lambda: ["olostep", "firecrawl", "keenable", "tinyfish"]
    )
    # The agents' /v1/web-search: each provider answers at most this many of
    # its searches a day; 0 means no cap.
    web_search_daily_cap: int = Field(default=200, ge=0)
    olostep_max_calls_per_run: int = Field(default=4, ge=0, le=20)
    # Shared across every run and worker (Redis). 0 = no daily cap. Credits
    # are spent by the call, so this is the hard stop on the monthly bill.
    olostep_max_calls_per_day: int = Field(default=0, ge=0)
    # Consecutive failures (timeouts, 5xx, 504) that open the breaker, and how
    # long it then refuses calls before letting one probe through.
    olostep_breaker_threshold: int = Field(default=3, ge=1)
    olostep_breaker_cooldown_seconds: int = Field(default=300, ge=1)
    # Olostep pacing, shared by every worker (Redis). A call queues for its
    # turn up to the wait below, then is refused and the next provider is
    # tried. Measured 22 Dec: the account answered 429 after about 30 searches
    # in one minute; Olostep publishes no per-minute number, and the Starter
    # plan allows 20 requests open at once. So: at most 30 calls in any
    # rolling minute (0 = no minute limit), the same 30 a minute one call
    # every 2 s gave before, at least 300 ms apart so a burst is not one
    # spike (0 = no spacing), and at most 6 open at once, as a call can take
    # up to about 25 s (0 = no limit). A 429 only pauses calls for the
    # cooldown below; they wait it out. A larger plan can raise all three.
    # Before 27 Dec it was one call every 2 s, which made the 20 searches of
    # one customer search take about a minute.
    olostep_max_calls_per_minute: int = Field(default=30, ge=0)
    olostep_min_interval_ms: int = Field(default=300, ge=0)
    olostep_max_in_flight: int = Field(default=6, ge=0)
    olostep_pace_max_wait_seconds: float = Field(default=40.0, gt=0, le=120)
    # After a 429 every worker pauses Olostep this long, or as long as its
    # Retry-After asks (up to a minute).
    olostep_rate_limited_cooldown_seconds: float = Field(default=10.0, gt=0, le=60)

    # Public company discovery (app/services/company_discovery.py): open-web
    # searches through Olostep for companies matching a structured request.
    # Off until a separately approved live test; the job re-checks it. Uses
    # the Olostep key above, never one of inroad-api's. The research caller
    # allow-lists and scopes apply.
    company_discovery_enabled: bool = False
    company_discovery_max_calls_per_run: int = Field(default=10, ge=1, le=20)
    # For everyone together. inroad-api gives each person 5 job searches an
    # hour, and one that finds nothing runs a second time with related roles,
    # so 10 people can use all of theirs. A run makes at most 10 Olostep calls.
    company_discovery_quota_runs_per_hour: int = Field(default=100, ge=1, le=500)

    # Customer search for the founder journey (app/pipelines/founder_customers/):
    # competitors, then customers, for a product brief from inroad-api. Off
    # by default; the job re-checks it. The research caller allow-lists and
    # scopes apply.
    customer_search_enabled: bool = False
    # Local places for it, read from Overture Maps' public files with DuckDB
    # (app/pipelines/founder_customers/steps/places/overture.py) and copied once per city.
    # On by default: free, no key.
    customer_search_places_enabled: bool = True
    customer_search_quota_runs_per_hour: int = Field(default=30, ge=1, le=500)
    # People search for the meet people journey (app/pipelines/people_search/):
    # public people for a "who to meet" brief from inroad-api. Off by default;
    # the job re-checks it. The research caller allow-lists and scopes apply.
    people_search_enabled: bool = False
    people_search_quota_runs_per_hour: int = Field(default=30, ge=1, le=500)

    # Explore the industry (app/pipelines/industry_explore/): one shared
    # package per open industry, refreshed daily, read by inroad-api with the
    # signals read scope. Off by default; every job re-checks it.
    industry_explore_enabled: bool = False

    # Company signals. All off: collection needs the global flag AND
    # the provider's flag, and must not be enabled before every enablement
    # gate is met (above all: a DML-only runtime database role; see
    # inroad-docs docs/architecture/services/sourcing.md). A job queued while
    # enabled does nothing once disabled.
    signal_collection_enabled: bool = False
    signal_provider_first_party_enabled: bool = False
    signal_provider_gdelt_enabled: bool = False
    # The reduced discovery a signal run would do for a company with no
    # registry and no recent research discovery. Off until its enablement
    # gates are recorded; its robots Disallow handling (gate 7) is website
    # discovery's.
    signal_discovery_fallback_enabled: bool = False
    # Hacker News hiring-thread intake.
    # Off: the cron then does nothing, and re-checks this on every run.
    hn_intake_enabled: bool = False
    # Hacker News job stories. Same rules.
    hn_job_intake_enabled: bool = False
    # Funding index: funding signals merged into rounds (app/services/funding_index.py).
    funding_index_enabled: bool = False
    # Investor portfolio pages read weekly (app/services/portfolio_intake.py).
    portfolio_intake_enabled: bool = False
    # Job index refresh: re-scans boards whose owner discovery proved, so
    # matches can answer from job_postings. Off: the cron then does nothing,
    # and re-checks this on every run.
    job_index_refresh_enabled: bool = False
    # The opportunity index (app/pipelines/job_seeker/): one table of evidence
    # that companies may hire, projected from open postings and hiring and
    # funding signals, searched by POST /v1/opportunities/search. Off: the
    # projection cron does nothing and the routes answer 503. Re-checked on
    # every run.
    opportunity_index_enabled: bool = False
    job_index_refresh_boards_per_run: int = Field(default=20, ge=1, le=200)
    # ATS probe: checks register-lead domains for a Greenhouse, Lever or Ashby
    # board and records the job count. Off: the cron then does nothing.
    ats_refresh_enabled: bool = False
    ats_refresh_domains_per_run: int = Field(default=50, ge=1, le=500)
    # Description retention: clears the full text of postings not seen on
    # their board for this many days (rows stay). Off: the cron then does
    # nothing, and re-checks this on every run.
    job_description_retention_enabled: bool = False
    job_description_retention_days: int = Field(default=30, ge=7, le=365)
    # The UK register of licensed sponsors (gov.uk, Open Government Licence):
    # a daily download, used only as a "licensed to sponsor" label. Off: the
    # cron then does nothing, and re-checks this on every run.
    uk_sponsor_register_enabled: bool = False
    # Company-register intakes. Each is off by default; its cron then does
    # nothing, and re-checks the flag on every run.
    sec_edgar_intake_enabled: bool = False
    ireland_cro_intake_enabled: bool = False
    singapore_acra_intake_enabled: bool = False
    canada_corporations_intake_enabled: bool = False
    bluesky_intake_enabled: bool = False
    uk_companies_house_intake_enabled: bool = False
    nl_ind_register_enabled: bool = False
    github_org_intake_enabled: bool = False
    sbir_intake_enabled: bool = False
    yc_intake_enabled: bool = False
    betalist_intake_enabled: bool = False
    # Turns register leads into domains (a verified name search), then starts
    # research for each. Needs OLOSTEP_API_KEY; re-checked on every run.
    register_processing_enabled: bool = False
    # Free open-data intakes (app/discovery/open_sources/). Each is off by
    # default; its cron then does nothing, and re-checks on every run.
    norway_brreg_intake_enabled: bool = False
    finland_prh_intake_enabled: bool = False
    czech_ares_intake_enabled: bool = False
    estonia_ariregister_intake_enabled: bool = False
    gleif_lei_intake_enabled: bool = False
    eu_cordis_intake_enabled: bool = False
    us_usaspending_intake_enabled: bool = False
    eu_ted_intake_enabled: bool = False
    france_sirene_intake_enabled: bool = False
    israel_companies_intake_enabled: bool = False
    eic_accelerator_intake_enabled: bool = False
    ats_board_list_intake_enabled: bool = False
    nih_reporter_intake_enabled: bool = False
    innovate_uk_intake_enabled: bool = False
    wikidata_founders_intake_enabled: bool = False
    remotive_jobs_intake_enabled: bool = False
    remoteok_jobs_intake_enabled: bool = False
    # Enrichment crons for existing leads (no key; each capped per day).
    yc_founders_enabled: bool = False
    hn_hiring_contacts_enabled: bool = False
    jobboard_deutschland_intake_enabled: bool = False
    # Free job feeds (app/discovery/open_sources/job_feeds.py), no key.
    jobtech_se_intake_enabled: bool = False
    weworkremotely_intake_enabled: bool = False
    himalayas_intake_enabled: bool = False
    jobicy_intake_enabled: bool = False
    workingnomads_intake_enabled: bool = False
    myjobmag_intake_enabled: bool = False
    nodesk_intake_enabled: bool = False
    landingjobs_intake_enabled: bool = False
    # Rendered through Olostep (needs OLOSTEP_API_KEY); 10 renders a day.
    workinluxembourg_jobs_enabled: bool = False
    # Keys for keyed open-data sources and tools. SecretStr: never logged.
    insee_sirene_api_key: SecretStr = SecretStr("")
    # Keys for the two keyed sources. SecretStr: never logged or echoed.
    uk_companies_house_api_key: SecretStr = SecretStr("")
    github_token: SecretStr = SecretStr("")
    # SEC asks every caller to identify itself: set a contact you own.
    sec_edgar_user_agent: str = "IntroLee/1.0 (abdulmoiz3140@gmail.com)"
    # Company discovery's open-web search for onsite requests, read by the
    # configured model (LLM_PROVIDER, gemini only for now) under a per-run
    # call budget. Off: discovery searches ATS boards only.
    company_discovery_open_web_enabled: bool = False
    # Runtime search (app/services/runtime_search.py): beside its ATS queries,
    # every discovery run also searches the job index widely (7 days, any
    # role or skill term) and the register leads. Off: ATS queries only.
    runtime_search_enabled: bool = True
    # Free live job searches (app/services/live_job_search.py): Workable's public
    # job search and NHS Jobs. No key. Off: neither is asked.
    live_job_search_enabled: bool = True
    # Himalayas' remote jobs beside them, only those also open on the
    # employer's own job board. Shown with Himalayas' link, as its terms ask.
    himalayas_job_search_enabled: bool = True
    runtime_search_timeout_seconds: float = Field(default=30.0, gt=0, le=120)

    # People evidence. All off, and
    # none of them is implied by any other flag. Flags never grant access:
    # every people route first needs service authentication
    # (app/core/service_auth.py), which does not exist yet, so the routes
    # answer 503 whatever these say.
    people_collection_enabled: bool = False
    people_provider_first_party_enabled: bool = False
    people_read_enabled: bool = False
    # Versioned HMAC keyring for the suppression ledger (D18):
    # `<version>:<active|verify>:<base64 key>,...`, injected from the secret
    # store. Never logged or echoed (SecretStr; validation errors carry a
    # code only). Required, and must parse, whenever a people flag is on.
    people_suppression_keys: SecretStr | None = None
    # Calling services may authenticate for each scope. Authorization on
    # top of authentication, never instead of it: empty refuses everyone.
    people_collect_callers: list[str] = Field(default_factory=list)
    people_read_callers: list[str] = Field(default_factory=list)
    # Per-caller request quotas (gate P4), keyed by the authenticated
    # service. Fixed windows in Redis; Redis unavailable refuses (503).
    # For everyone together: one "meet people" search reads up to 5 company
    # team pages a round, so 10 an hour was two searches for all users.
    people_quota_run_requests_per_hour: int = Field(default=100, ge=1, le=1000)
    people_quota_status_requests_per_minute: int = Field(default=60, ge=1, le=6000)
    people_quota_read_requests_per_minute: int = Field(default=30, ge=1, le=6000)
    # Runs pending or running at once, across all callers. Each run is one
    # job, so this bounds concurrent people collection.
    people_max_live_runs: int = Field(default=2, ge=1, le=20)

    # verification keys (app/core/service_auth_keys.py documents the
    # JSON shape). Public keys only. Empty: no binding, every authenticated
    # route answers 503. Malformed: refuse to start.
    service_auth_trusted_issuers: str = ""
    # Research callers, same rules as the people allow-lists above.
    research_collect_callers: list[str] = Field(default_factory=list)
    research_read_callers: list[str] = Field(default_factory=list)
    # For everyone together. inroad-api gives each person 10 an hour, so 10
    # people can use all of theirs.
    research_quota_run_requests_per_hour: int = Field(default=100, ge=1, le=1000)
    research_quota_status_requests_per_minute: int = Field(default=120, ge=1, le=6000)
    # Company-signal callers, same rules again. Signal reads are shared public
    # data, but only an authenticated, listed service may read them.
    signal_collect_callers: list[str] = Field(default_factory=list)
    signal_read_callers: list[str] = Field(default_factory=list)
    # For everyone together, one per company researched, so as many as above.
    signal_quota_run_requests_per_hour: int = Field(default=100, ge=1, le=1000)
    signal_quota_status_requests_per_minute: int = Field(default=120, ge=1, le=6000)
    signal_quota_read_requests_per_minute: int = Field(default=60, ge=1, le=6000)

    @model_validator(mode="after")
    def _service_auth_keys_parse(self) -> Settings:
        # Raises ServiceAuthSettingsError (not ValueError) so pydantic cannot
        # wrap it with the input attached.
        parse_trusted_issuers(self.service_auth_trusted_issuers)
        return self

    @model_validator(mode="after")
    def _openai_model_is_supported(self) -> Settings:
        if self.openai_model not in OPENAI_MODELS:
            raise ValueError(f"OPENAI_MODEL must be one of {sorted(OPENAI_MODELS)}")
        return self

    @model_validator(mode="after")
    def _require_own_queue(self) -> Settings:
        if self.arq_queue_name in ("", "arq:queue"):
            raise ValueError("ARQ_QUEUE_NAME must be set, and not to arq's shared default")
        return self

    @model_validator(mode="after")
    def _require_database_url_outside_development(self) -> Settings:
        if self.env != "development" and not self.database_url:
            raise ValueError("DATABASE_URL is required when ENV is not 'development'")
        return self

    @property
    def any_people_flag(self) -> bool:
        return (
            self.people_collection_enabled
            or self.people_provider_first_party_enabled
            or self.people_read_enabled
        )

    @model_validator(mode="after")
    def _people_fail_closed(self) -> Settings:
        """Refuse to start rather than run people code half-configured.

        Raises PeopleSettingsError, not ValueError: pydantic would wrap a
        ValueError in a ValidationError whose errors() carries the whole
        input - the keyring included - for anything that logs it. The
        message names the setting and a code, never a value."""
        if self.any_people_flag and "env" not in self.model_fields_set:
            # The default ENV is development; a production process that
            # forgot to set it must not run people code on that default.
            raise PeopleSettingsError("ENV must be set explicitly when a people flag is enabled")
        if self.any_people_flag and self.people_suppression_keys is None:
            raise PeopleSettingsError(
                "PEOPLE_SUPPRESSION_KEYS is required when a people flag is enabled"
            )
        if self.people_suppression_keys is not None:
            try:
                Keyring.parse(self.people_suppression_keys.get_secret_value())
            except SuppressionUnavailableError as exc:
                raise PeopleSettingsError(
                    f"PEOPLE_SUPPRESSION_KEYS refused: {exc.code.value}"
                ) from None
        return self


@dataclass(frozen=True)
class WebProviderLimits:
    min_interval_ms: int
    max_calls_per_day: int
    # 0 = no such limit. Only Olostep has settings for these so far.
    max_calls_per_minute: int = 0
    max_in_flight: int = 0
    rate_limited_cooldown_seconds: float = 2.0
    # None = the shared wait, OLOSTEP_PACE_MAX_WAIT_SECONDS.
    pace_max_wait_seconds: float | None = None


def web_provider_keys(provider: str, source: Settings | None = None) -> list[str]:
    """A provider's keys in order, blanks and repeats dropped. Olostep's single
    OLOSTEP_API_KEY comes first, so an existing setup keeps working."""
    current = source or settings
    raw = {
        "olostep": [current.olostep_api_key, current.olostep_api_keys],
        "firecrawl": [current.firecrawl_api_keys],
        "tavily": [current.tavily_api_keys],
        "tinyfish": [current.tinyfish_api_keys],
        "keenable": [current.keenable_api_keys],
    }.get(provider, [])
    keys: list[str] = []
    for secret in raw:
        for key in secret.get_secret_value().split(","):
            if key.strip() and key.strip() not in keys:
                keys.append(key.strip())
    return keys


def web_provider_limits(provider: str, source: Settings | None = None) -> WebProviderLimits:
    current = source or settings
    if provider == "firecrawl":
        return WebProviderLimits(
            current.firecrawl_min_interval_ms, current.firecrawl_max_calls_per_day
        )
    if provider == "tavily":
        return WebProviderLimits(current.tavily_min_interval_ms, current.tavily_max_calls_per_day)
    if provider == "tinyfish":
        return WebProviderLimits(
            current.tinyfish_min_interval_ms,
            current.tinyfish_max_calls_per_day,
            max_calls_per_minute=current.tinyfish_max_calls_per_minute,
            pace_max_wait_seconds=current.tinyfish_pace_max_wait_seconds,
        )
    if provider == "keenable":
        return WebProviderLimits(
            current.keenable_min_interval_ms, current.keenable_max_calls_per_day
        )
    return WebProviderLimits(
        current.olostep_min_interval_ms,
        current.olostep_max_calls_per_day,
        max_calls_per_minute=current.olostep_max_calls_per_minute,
        max_in_flight=current.olostep_max_in_flight,
        rate_limited_cooldown_seconds=current.olostep_rate_limited_cooldown_seconds,
    )


settings = Settings()
