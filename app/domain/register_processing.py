"""Types for turning register leads into company domains. Pure."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class RegisterProcessingPolicy:
    batch_size: int = 20  # leads claimed per run
    max_candidates: int = 3  # domains verified per lead
    research_max_age_seconds: int = 30 * 24 * 3600  # reuse a recent run
    skip_research: bool = False  # True: find and store the domain only


DEFAULT_PROCESSING_POLICY = RegisterProcessingPolicy()


@dataclass(frozen=True)
class Lead:
    id: uuid.UUID
    name: str
    country: str
    domain: str | None = None  # already known: no name search


class LeadOutcome(StrEnum):
    RESEARCH_STARTED = "research_started"
    DOMAIN_FOUND = "domain_found"
    NO_DOMAIN = "no_domain"
    RETRY_LATER = "retry_later"


class SearchUnavailableError(Exception):
    """The name search failed for a reason that may pass; the lead stays
    unprocessed."""
