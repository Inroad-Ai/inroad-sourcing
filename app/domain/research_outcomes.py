"""Research run failure codes, their public messages, and which of them a
caller may retry. Codes and messages are exposed through the status API, so
they are fixed strings: never exception text."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum
from uuid import UUID

RESEARCH_JOB_NAME = "research_company"

# Claims a run may make in total, across worker deaths, lease expiries and
# caller retries. The third expiry ends the run as `abandoned`.
MAX_ATTEMPTS = 3
# The claim's lease, renewed every HEARTBEAT_INTERVAL while the worker runs.
# Four renewals fit in one lease, so a missed heartbeat or two is survivable.
CLAIM_TTL = timedelta(minutes=2)
HEARTBEAT_INTERVAL = timedelta(seconds=30)


def research_job_id(run_id: UUID, attempt: int) -> str:
    """One job per (run, attempt the job will make). A second enqueue for
    the same attempt - a duplicate sweep, a retry racing recovery - is
    refused by arq while the first is queued or its result is kept."""
    return f"research:{run_id}:{attempt}"


class ResearchRunErrorCode(StrEnum):
    UNEXPECTED_ERROR = "unexpected_error"
    DISCOVERY_FAILED = "discovery_failed"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    # Written by earlier code on cancellation; kept so those runs stay
    # readable and retryable.
    INTERRUPTED = "interrupted"
    ABANDONED = "abandoned"
    DISPATCH_FAILED = "dispatch_failed"
    DISPATCH_LOST = "dispatch_lost"


RUN_ERROR_MESSAGES: dict[ResearchRunErrorCode, str] = {
    ResearchRunErrorCode.UNEXPECTED_ERROR: "The research job failed unexpectedly.",
    ResearchRunErrorCode.DISCOVERY_FAILED: "Website discovery failed.",
    ResearchRunErrorCode.DEADLINE_EXCEEDED: "The research job ran out of time.",
    ResearchRunErrorCode.INTERRUPTED: "The research job was interrupted.",
    ResearchRunErrorCode.ABANDONED: "The research job stopped without finishing.",
    ResearchRunErrorCode.DISPATCH_FAILED: "Could not enqueue the research job",
    ResearchRunErrorCode.DISPATCH_LOST: "The research job was never picked up.",
}

# Failures about the run's execution, not its target. `discovery_failed`
# (the site itself refused or does not exist) and `unexpected_error` (a bug
# would repeat) are deliberately not retryable.
RETRYABLE_ERROR_CODES = frozenset(
    {
        ResearchRunErrorCode.DEADLINE_EXCEEDED,
        ResearchRunErrorCode.INTERRUPTED,
        ResearchRunErrorCode.ABANDONED,
        ResearchRunErrorCode.DISPATCH_FAILED,
        ResearchRunErrorCode.DISPATCH_LOST,
    }
)
