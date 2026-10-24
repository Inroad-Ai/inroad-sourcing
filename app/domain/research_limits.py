"""The per-run ceilings a research job runs under. The normal worker uses
DEFAULT_RESEARCH_LIMITS - exactly the policy defaults. A bounded test runner
(scripts/run_one_research_job.py) passes tighter ones through arq's ctx."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.domain.extraction import DEFAULT_EXTRACTION_POLICY, ExtractionPolicy
from app.domain.website_crawl import DEFAULT_CRAWL_POLICY, CrawlPolicy
from app.domain.website_discovery import DEFAULT_POLICY as DEFAULT_DISCOVERY_POLICY
from app.domain.website_discovery import DiscoveryPolicy


@dataclass(frozen=True)
class ResearchLimits:
    discovery: DiscoveryPolicy = field(default_factory=lambda: DEFAULT_DISCOVERY_POLICY)
    crawl: CrawlPolicy = field(default_factory=lambda: DEFAULT_CRAWL_POLICY)
    extraction: ExtractionPolicy = field(default_factory=lambda: DEFAULT_EXTRACTION_POLICY)
    # None: settings.llm_max_output_tokens.
    llm_max_output_tokens: int | None = None
    # Per request. None: settings.llm_max_input_tokens. Enforced by the
    # Gemini provider; the Anthropic one bounds input by chunk size only.
    llm_max_input_tokens: int | None = None
    # Billable model requests for the whole run, retries included. None: as
    # many as the extraction policy could ever make.
    llm_max_calls: int | None = None
    # Hosts the run may contact at all (app/net/containment.py). None: any
    # public host the SSRF checks allow, as in normal runs.
    allowed_hosts: frozenset[str] | None = None
    # Billable Olostep requests for the run, retries included. None: settings
    # (olostep_max_calls_per_run when collection is enabled, else 0). 0: off.
    olostep_max_calls: int | None = None

    def __post_init__(self) -> None:
        if self.llm_max_output_tokens is not None and self.llm_max_output_tokens < 1:
            raise ValueError("llm_max_output_tokens must be positive")
        if self.llm_max_input_tokens is not None and self.llm_max_input_tokens < 1:
            raise ValueError("llm_max_input_tokens must be positive")
        if self.llm_max_calls is not None and self.llm_max_calls < 1:
            raise ValueError("llm_max_calls must be positive")
        if self.olostep_max_calls is not None and self.olostep_max_calls < 0:
            raise ValueError("olostep_max_calls must not be negative")
        if self.allowed_hosts is not None and not self.allowed_hosts:
            raise ValueError("allowed_hosts, when set, must name at least one host")

    @property
    def max_calls(self) -> int:
        if self.llm_max_calls is not None:
            return self.llm_max_calls
        return self.extraction.max_total_tasks * self.extraction.max_attempts


DEFAULT_RESEARCH_LIMITS = ResearchLimits()
