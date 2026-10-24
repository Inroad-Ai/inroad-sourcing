"""Retention and erasure policy specification (PR #8). Pure. See
docs/people/DESIGN.md sections 8.3-8.5.

The values are PROVISIONAL pending legal approval (gate P1, decision D5).
Stage 2 implements the purge and erasure in SQL definer functions; these
functions are the specification that SQL must match (a parity test lands
with it). Retention is driven by observation time (`last_observed_at`),
never by write time.

Boundaries: a row observed exactly `observation_retention` ago is still
retained (and may still be current); one microsecond later it is
purgeable. Currency windows are never longer than retention
(people_currency enforces it), so nothing purgeable reads as current."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.domain.people import PeopleInvariantError


class RowClass(StrEnum):
    AFFILIATION = "affiliation"
    ROLE = "role"
    CHANNEL = "channel"
    PERSON = "person"
    EVIDENCE = "evidence"
    ABSENCE = "absence"
    PAGE_REVISION = "page_revision"
    PAGE = "page"
    RUN = "run"
    ATTEMPT = "attempt"
    COLLECTION_STATE = "collection_state"
    SUPPRESSION = "suppression"


@dataclass(frozen=True)
class RetentionPolicy:
    observation_retention: timedelta = timedelta(days=90)
    absence_retention: timedelta = timedelta(days=90)
    page_revision_retention: timedelta = timedelta(days=90)
    operational_retention: timedelta = timedelta(days=365)
    # Procedural (operator-deleted validation output), recorded for gate P3.
    review_output_retention: timedelta = timedelta(days=30)

    def __post_init__(self) -> None:
        for name in (
            "observation_retention",
            "absence_retention",
            "page_revision_retention",
            "operational_retention",
            "review_output_retention",
        ):
            if getattr(self, name) <= timedelta(0):
                raise ValueError(f"{name} must be positive")


DEFAULT_RETENTION_POLICY = RetentionPolicy()

# Personal-data classes (DESIGN.md 8.1 A-C): the purge and erasure scope.
PERSONAL_ROW_CLASSES: frozenset[RowClass] = frozenset(
    {
        RowClass.AFFILIATION,
        RowClass.ROLE,
        RowClass.CHANNEL,
        RowClass.PERSON,
        RowClass.EVIDENCE,
        RowClass.ABSENCE,
        RowClass.PAGE_REVISION,
        RowClass.PAGE,
    }
)

# Child-first deletion order for purge and erasure, so every delete runs
# with foreign keys enforced (D16): evidence cites roles, channels,
# affiliations and revisions; roles hang off affiliations; absences and
# channels off persons; revisions off pages.
DELETION_ORDER: tuple[RowClass, ...] = (
    RowClass.EVIDENCE,
    RowClass.ABSENCE,
    RowClass.ROLE,
    RowClass.CHANNEL,
    RowClass.AFFILIATION,
    RowClass.PERSON,
    RowClass.PAGE_REVISION,
    RowClass.PAGE,
)


def _age(since: datetime, now: datetime) -> timedelta:
    for value in (since, now):
        if value.tzinfo is None or value.utcoffset() is None:
            raise PeopleInvariantError("retention times must be timezone-aware")
    return now - since


def observation_expired(
    last_observed_at: datetime, now: datetime, *, policy: RetentionPolicy = DEFAULT_RETENTION_POLICY
) -> bool:
    """Affiliation, role or channel (person or company subject)."""
    return _age(last_observed_at, now) > policy.observation_retention


def person_purgeable(*, remaining_affiliations: int, remaining_channels: int) -> bool:
    """A person row goes when nothing about them is left. Evidence and
    absences go with it."""
    return remaining_affiliations == 0 and remaining_channels == 0


def absence_expired(
    observed_at: datetime, now: datetime, *, policy: RetentionPolicy = DEFAULT_RETENTION_POLICY
) -> bool:
    return _age(observed_at, now) > policy.absence_retention


def page_revision_purgeable(
    *,
    referenced: bool,
    last_observed_at: datetime,
    now: datetime,
    policy: RetentionPolicy = DEFAULT_RETENTION_POLICY,
) -> bool:
    """Only once no evidence or absence cites it - evidence must always be
    able to show the revision it was read from."""
    return not referenced and _age(last_observed_at, now) > policy.page_revision_retention


def page_purgeable(*, remaining_revisions: int) -> bool:
    return remaining_revisions == 0


def operational_expired(
    created_at: datetime, now: datetime, *, policy: RetentionPolicy = DEFAULT_RETENTION_POLICY
) -> bool:
    """Runs, attempts and collection states: no personal data."""
    return _age(created_at, now) > policy.operational_retention


def suppression_expired() -> bool:
    """Suppression and erasure-request rows are never purged by retention:
    they are what keeps erased people from being collected again. Their
    bound is a legal decision (gate P1), not a timer here."""
    return False


# What erasure is and is not (DESIGN.md 8.5). Stated as data so the claim
# made to a requester is reviewed alongside the code, never improvised.
ERASURE_SCOPE_STATEMENT = (
    "Erased from the live database and its streaming replicas at once, and "
    "suppressed against re-collection. Copies in backups and WAL archives "
    "persist until those expire; any restore replays erasures before "
    "collection or reads resume. Copies already read by other services are "
    "outside this database."
)
