"""Offline GDELT provider validation - NO request to GDELT, ever. Run by a
person; never in CI.

GDELT's live validation (DESIGN.md section 15, gate 3) is deferred: its
own about page does not restrict use (not a legal review), but its
operational limits are not officially documented
(docs/signals/validation/REPORT.md section 4). Until they are, this measures
everything that does not need GDELT itself, through the production
GdeltSignalProvider and the production rate gate:

- response handling: empty, malformed, error-page, rate-limited and
  server-error responses -> outcome, failure code, requests made, and
  that a failure is never reported as an empty success;
- pacing: real Redis, the production RateGatePolicy (one slot per
  min_interval, Redis TIME), measured spacing between consecutive requests
  from separate runs;
- cooldown: a 429 sets the shared cooldown; the next run is refused by the
  gate without a request;
- budget: requests per run against the provider's ceiling;
- identity: a labelled, SYNTHETIC headline set (written for this test, not
  real coverage) -> claims vs labels. This measures the rules, not GDELT's
  real-world ambiguity; that needs the live probe.

Responses are scripted in-process (httpx.MockTransport); the Redis keys use
a private prefix and are deleted afterwards.

    uv run python scripts/validate_gdelt_offline.py \
        --out docs/signals/validation/evidence/gdelt-offline.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from redis.asyncio import Redis

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.rate_gate import RedisRateGate  # noqa: E402
from app.core.settings import settings  # noqa: E402
from app.domain.budget import SignalBudget  # noqa: E402
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY  # noqa: E402
from app.domain.signals import SignalProvider  # noqa: E402
from app.services.gdelt_signals import GdeltRequest, GdeltSignalProvider  # noqa: E402

GDELT = SignalProvider.GDELT
LIMITS = DEFAULT_SIGNAL_POLICY.limits_for(GDELT)
SEEN = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")

# Synthetic, labelled headlines for a company whose own site names it
# "Acme Robotics". label: (signal_type, role) expected, or None.
COMPANY = GdeltRequest(
    domain="acmerobotics.com", company_site="acmerobotics.com", company_names=("Acme Robotics",)
)
LABELLED: list[tuple[str, tuple[str, str | None] | None]] = [
    ("Acme Robotics raises $40M Series B", ("funding", None)),
    ("Acme Robotics Raises $40 Million In Series B Funding", ("funding", None)),
    ("Acme Robotics acquires Initech Labs", ("acquisition", "acquirer")),
    ("Globex acquires Acme Robotics", ("acquisition", "acquired")),
    ("Acme Robotics Acquired By Globex", ("acquisition", "acquired")),
    ("Acme Robotics appoints Jane Doe as CFO", ("leadership_change", "joined")),
    ("Acme Robotics partners with Globex", ("partnership", None)),
    ("Acme Robotics lays off 10% of staff", ("layoff", None)),
    ("Acme Robotics launches Atlas Arm", ("product_launch", None)),
    ("Acme Robotics opens office in Berlin", ("expansion", None)),
    # Must produce nothing.
    ("Globex acquires Acme Robotics' warehouse unit", None),
    ("Globex acquires Acme Robotics Health from its founders", None),
    ("Acme Robotics raises $40M, sources say", None),
    ("Acme Robotics to be acquired by Globex, report says", None),
    ("Acme Robotics raises $1 million for charity", None),
    ("Acme Robotics Cuts 10% Of Staff Costs", None),
    ("Customer of Acme Robotics raises $10M", None),
    ("Why Acme Robotics could raise $100M", None),
    ("Acme Robotics rival Globex raises $50M", None),
    ("Analysts weigh whether Acme Robotics will be acquired", None),
    ("Acme Robotics CEO says it may acquire Initech", None),
    ("Acme Robotics' supplier Globex raises $20M", None),
    ("Acme Robotics stock falls after earnings", None),
    ("Acme Robotics reportedly in talks to acquire Initech", None),
]


def _article(title: str, index: int, **extra: Any) -> dict[str, Any]:
    return {
        "url": f"https://news{index % 5}.example.org/story/{index}",
        "title": title,
        "seendate": SEEN,
        "domain": f"news{index % 5}.example.org",
        "language": "English",
        **extra,
    }


def _response(status: int, body: Any = None, *, raw: bytes | None = None, kind: str = "json"):
    """A factory for a streamed response (SafeFetcher reads bodies as a
    stream, as from a real connection)."""
    content = raw if raw is not None else json.dumps(body).encode() if body is not None else b""
    headers = {"content-type": "application/json" if kind == "json" else "text/html"}
    return lambda: httpx.Response(status, headers=headers, stream=httpx.ByteStream(content))


class _Scripted(httpx.AsyncBaseTransport):
    def __init__(self, responses: tuple[Callable[[], httpx.Response], ...]) -> None:
        self.queue = list(responses)
        self.hits: list[float] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.gdeltproject.org", "only the API host is ever requested"
        self.hits.append(time.monotonic())
        answer = self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]
        return answer()


def _transport(*responses: Callable[[], httpx.Response]) -> tuple[_Scripted, list[float]]:
    transport = _Scripted(responses)
    return transport, transport.hits


class _Open:
    """A gate that always admits - for the handling and identity checks,
    where pacing is not what is measured."""

    async def acquire(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def cooldown(self) -> None:
        return None


async def _run(gate: Any, *responses: Callable[[], httpx.Response]) -> tuple[Any, list[float]]:
    transport, hits = _transport(*responses)
    provider = GdeltSignalProvider(gate=gate, transport=transport)
    batch = await provider.collect(COMPANY, SignalBudget(DEFAULT_SIGNAL_POLICY))
    return batch, hits


def _summary(batch: Any, hits: list[float]) -> dict[str, Any]:
    return {
        "outcome": batch.outcome.value,
        "failure_code": batch.failure_code.value if batch.failure_code else None,
        "requests": len(hits),
        "items": len(batch.items),
        "within_ceiling": len(hits) <= LIMITS.max_requests,
    }


async def response_handling() -> dict[str, Any]:
    cases: dict[str, tuple[Callable[[], httpx.Response], ...]] = {
        "empty_list": (_response(200, {"articles": []}),),
        "empty_object": (_response(200, {}),),
        "malformed_json": (_response(200, raw=b"not json"),),
        "html_error_page": (
            _response(200, raw=b"<html>Please limit requests</html>", kind="html"),
        ),
        "rate_limited_429": (_response(429),),
        "server_error_500": (_response(500),),
        "bad_gateway_then_ok": (
            _response(502),
            _response(200, {"articles": [_article(LABELLED[0][0], 0)]}),
        ),
        "partially_malformed_records": (
            _response(
                200, {"articles": [_article(LABELLED[0][0], 0), {"title": 7}, {"url": None}]}
            ),
        ),
    }
    results = {}
    for name, responses in cases.items():
        batch, hits = await _run(_Open(), *responses)
        results[name] = _summary(batch, hits)
    # The invariant that matters: a response that is not a usable listing
    # is never a successful empty collection. `{}` is treated as GDELT's "no
    # results" by design (DESIGN.md section 6) - an assumption only the live
    # probe can confirm, so it is reported separately, not counted as proven.
    results["failure_never_reported_as_empty_success"] = all(
        r["outcome"] != "succeeded"
        for name, r in results.items()
        if name not in ("empty_list", "empty_object", "bad_gateway_then_ok")
    )
    results["assumption_pending_live_check"] = (
        "an `{}` body is GDELT's empty result (read as succeeded, zero items)"
    )
    return results


async def identity() -> dict[str, Any]:
    articles = [_article(title, index) for index, (title, _) in enumerate(LABELLED)]
    batch, hits = await _run(_Open(), _response(200, {"articles": articles}))
    produced: dict[str, set[tuple[str, str | None]]] = {}
    for item in batch.items:
        produced[item.source.title] = {
            (c.signal_type.value, c.claim_role.value if c.claim_role else None)
            for c in item.candidates
        }
    rows = []
    tp = fp = fn = tn = 0
    for title, label in LABELLED:
        got = produced.get(title, set())
        if label is None:
            if got:
                fp += 1
            else:
                tn += 1
        elif label in got and len(got) == 1:
            tp += 1
        else:
            fn += 1
            if got:
                fp += 1
        rows.append({"title": title, "label": label, "produced": sorted(got)})
    provenance = {
        (c.claim_source.value, c.evidence_check.value, c.independent_verification.value)
        for item in batch.items
        for c in item.candidates
    }
    return {
        "note": "synthetic headlines written for this check; not real GDELT coverage",
        "headlines": len(LABELLED),
        "should_produce": sum(label is not None for _, label in LABELLED),
        "true_positive": tp,
        "false_positive": fp,
        "false_negative": fn,
        "true_negative": tn,
        "precision": round(tp / (tp + fp), 3) if tp + fp else None,
        "recall": round(tp / (tp + fn), 3) if tp + fn else None,
        "provenance": sorted(provenance),
        "event_date_from_seendate": sum(
            c.event_date is not None for item in batch.items for c in item.candidates
        ),
        "record_urls_fetched": len(hits) - 1,
        "rows": rows,
    }


async def pacing_and_cooldown() -> dict[str, Any]:
    client = Redis.from_url(settings.redis_url)
    prefix = f"validation:gdelt:{uuid.uuid4().hex[:10]}"
    policy = LIMITS.rate_gate
    assert policy is not None
    gate = RedisRateGate(client, GDELT, policy, key_prefix=prefix)
    ok = _response(200, {"articles": []})
    try:
        times: list[float] = []
        for _ in range(3):  # three separate runs, back to back
            _, hits = await _run(gate, ok)
            times.extend(hits)
        spacing = [round(b - a, 2) for a, b in zip(times, times[1:], strict=False)]

        limited, limited_hits = await _run(gate, _response(429))
        after, after_hits = await _run(gate, ok)
        return {
            "policy": {
                "min_interval_s": policy.min_interval.total_seconds(),
                "max_wait_s": policy.max_wait.total_seconds(),
                "cooldown_after_429_s": policy.cooldown_after_rate_limited.total_seconds(),
            },
            "spacing_between_runs_s": spacing,
            "min_spacing_respected": all(
                gap >= policy.min_interval.total_seconds() - 0.05 for gap in spacing
            ),
            "after_429": _summary(limited, limited_hits),
            "next_run_during_cooldown": _summary(after, after_hits),
            "cooldown_blocks_without_request": len(after_hits) == 0,
        }
    finally:
        keys = [key async for key in client.scan_iter(f"{prefix}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    started = datetime.now(UTC)
    report = {
        "tool": "scripts/validate_gdelt_offline.py",
        "kind": "offline, automated; no request was made to GDELT",
        "started_at": started.isoformat(timespec="seconds"),
        "limits": {
            "max_requests_per_run": LIMITS.max_requests,
            "max_records": LIMITS.max_items_per_source,
            "deadline_s": LIMITS.deadline_seconds,
            "lookback_days": LIMITS.lookback.days,
            "recollect_interval_h": LIMITS.min_recollect_interval / timedelta(hours=1),
        },
        "response_handling": await response_handling(),
        "identity": await identity(),
        "pacing": await pacing_and_cooldown(),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: report[k] for k in ("response_handling",)}, indent=1)[:2000])
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
