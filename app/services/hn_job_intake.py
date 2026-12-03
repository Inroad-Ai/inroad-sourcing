"""One run of the Hacker News job-story intake (DESIGN.md section 19,
"Job stories"). HN lists its job stories at `/v0/jobstories` (about the
last two months, a few dozen); every run reads all of them, which is a few
dozen requests, so an edit or a deletion is seen within one interval.

Each live story is recorded like a thread post (HnPostRecorder): stored,
its company matched to a domain once, and for a resolved match a hiring
signal dated by the day it was posted. A story the API reports deleted is
removed and its signals retired. A story that drops off the list is only
old, not gone: nothing happens to it, and it stops being current with the
hiring window."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from app.core.logging import exception_fields
from app.domain.budget import FeedBudget
from app.domain.signal_identity import ResolutionStatus
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signal_policy import DEFAULT_HN_POLICY, HnIntakePolicy
from app.domain.signals import SignalFailureCode
from app.services.hn_client import HnClient, HnFetchError
from app.services.hn_ingest import HnPostRecorder
from app.services.identity_matcher import MatchStopped
from app.signals.hn_claims import JOB_STORY, job_event_date

logger = logging.getLogger(__name__)


@dataclass
class JobIntakeReport:
    outcome: ProviderOutcome | None = None
    failure_code: SignalFailureCode | None = None
    listed: int = 0
    read: int = 0
    removed: int = 0
    skipped: int = 0
    recorded: int = 0
    decided: int = 0
    signals: int = 0
    retired: int = 0
    requests_made: int = 0
    decisions: dict[str, int] = field(default_factory=dict)


class HnJobIntake:
    def __init__(
        self,
        *,
        client: HnClient,
        recorder: HnPostRecorder,
        policy: HnIntakePolicy = DEFAULT_HN_POLICY,
    ) -> None:
        self._client = client
        self._recorder = recorder
        self._policy = policy

    async def run(self) -> JobIntakeReport:
        report = JobIntakeReport()
        budget = self._client.budget()
        try:
            report.failure_code = await self._run(report, budget)
        except HnFetchError as exc:
            report.failure_code = exc.code
            report.outcome = ProviderOutcome.FAILED
        if report.outcome is None:
            report.outcome = (
                ProviderOutcome.SUCCEEDED
                if report.failure_code is None
                else ProviderOutcome.PARTIAL
            )
        report.requests_made = budget.requests_made
        logger.info("signals.hn.job_intake", extra={"extra_fields": _log_fields(report)})
        return report

    async def _run(self, report: JobIntakeReport, budget: FeedBudget) -> SignalFailureCode | None:
        ids = await self._client.job_story_ids(budget)
        report.listed = len(ids)
        batch = await self._client.job_posts(ids, budget)
        report.read, report.skipped = len(batch.posts), len(batch.skipped)
        for item_id in batch.removed:
            try:
                report.retired += await self._recorder.remove(item_id)
            except Exception as exc:  # noqa: BLE001 - retried on the next run
                logger.warning(
                    "signals.hn.remove_failed", extra={"extra_fields": exception_fields(exc)}
                )
                return SignalFailureCode.PERSIST_FAILED
            report.removed += 1

        match_budget = FeedBudget(
            max_requests=self._policy.match_max_requests,
            deadline_seconds=self._policy.match_deadline_seconds,
        )
        for post in batch.posts:
            event_date = job_event_date(post)
            if event_date is None:
                report.skipped += 1
                continue
            try:
                result = await self._recorder.record(post, event_date, match_budget, rule=JOB_STORY)
            except MatchStopped as exc:
                return exc.code
            except Exception as exc:  # noqa: BLE001 - one story must not lose the others
                logger.warning(
                    "signals.hn.record_failed", extra={"extra_fields": exception_fields(exc)}
                )
                return SignalFailureCode.PERSIST_FAILED
            report.recorded += 1
            report.decided += int(result.decided_now)
            report.retired += result.retired
            report.signals += int(result.signal_id is not None)
            if result.decision is not None:
                key = result.decision.value
                report.decisions[key] = report.decisions.get(key, 0) + 1
        return batch.stopped_by


def _log_fields(report: JobIntakeReport) -> dict[str, object]:
    return {
        "outcome": report.outcome.value if report.outcome else None,
        "failure_code": report.failure_code.value if report.failure_code else None,
        "listed": report.listed,
        "read": report.read,
        "recorded": report.recorded,
        "decided": report.decided,
        "resolved": report.decisions.get(ResolutionStatus.RESOLVED.value, 0),
        "signals": report.signals,
        "retired": report.retired,
        "requests_made": report.requests_made,
    }
