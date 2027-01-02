"""What one scheduled intake did, told by the code that did it.

A job calls `report` with its counts; SafeFetcher calls `note_failure` for
every request that failed. Both do nothing outside a recorded run
(app/jobs/intake_runs.py), so the same code runs unrecorded anywhere else.
Only codes and counts are kept: never a message, a URL or page text."""

from __future__ import annotations

from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum

MAX_CODE_LENGTH = 60


class IntakeStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"  # some of it was read, some failed or a limit was hit
    FAILED = "failed"


MISSING_KEY = "missing_key"
QUOTA_USED_UP = "quota_used_up"
UNREADABLE_ANSWER = "unreadable_answer"  # it answered, but not in the expected form


@dataclass
class IntakeLog:
    status: IntakeStatus | None = None
    reason: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    failures: Counter[str] = field(default_factory=Counter)


current: ContextVar[IntakeLog | None] = ContextVar("intake_log", default=None)


def note_failure(code: str) -> None:
    log = current.get()
    if log is not None:
        log.failures[code[:MAX_CODE_LENGTH]] += 1


def report(*, status: IntakeStatus | None = None, reason: str | None = None, **counts: int) -> None:
    """With no status: failed or partial when `reason` or a `failed` count says
    so, otherwise succeeded. With no reason: the failure seen most often."""
    log = current.get()
    if log is None:
        return
    log.counts = {key: int(value) for key, value in counts.items()}
    failed, requests = counts.get("failed", 0), counts.get("requests", 0)
    if status is None:
        got_something = requests > failed or any(
            value for key, value in counts.items() if key not in ("failed", "requests")
        )
        if not failed and reason is None:
            status = IntakeStatus.SUCCEEDED
        else:
            status = IntakeStatus.PARTIAL if got_something else IntakeStatus.FAILED
    if status is not IntakeStatus.SUCCEEDED and reason is None:
        reason = log.failures.most_common(1)[0][0] if log.failures else UNREADABLE_ANSWER
    log.status, log.reason = status, reason[:MAX_CODE_LENGTH] if reason else None
