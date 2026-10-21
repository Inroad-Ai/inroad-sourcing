"""Manual first-party signal provider validation - run by a person against a
small sample of real, public company sites, NEVER in CI (no test may depend
on a live site).

This is the measurement behind docs/signals/validation/REPORT.md and the
first-party half of DESIGN.md section 15's "provider validation" gate. It
runs the production FirstPartySignalProvider - same policy, same request
ceiling, same robots.txt handling, same SafeFetcher with its SSRF checks -
for each domain, writes nothing to any database, and measures:

- discovery: sources found by kind (feed / listing page) and how they were
  found; sources read; items seen;
- parsing: feeds and pages that parsed, failure codes;
- classification: candidates by type, rule and participant basis;
- dates: event dates by basis and precision, publication dates by source,
  read-time freshness (how often `recency_unconfirmed`);
- network: requests (from the wire and from the budget - they must agree),
  status classes, redirects, retries, limits hit;
- robots: every request re-checked against the robots.txt the run itself
  received for that host (zero violations expected), X-Robots-Tag headers
  seen and whether any such page produced an item.

Pacing: requests are sequential with a pause before each (default 1 s), on
top of the provider's own per-run ceiling (40 requests). Use only public
sites you are comfortable probing; this is the traffic the service would
send.

Output:
- `--out` (in the repository is fine): aggregate measurements and
  sanitized examples only - signal type, rule, basis, date basis, the URL
  path, and a hash of the title. No titles, excerpts or page text.
- `--review-out` (must be OUTSIDE the repository): one JSON line per
  candidate with its title, excerpts and dates, for a human reviewer to
  judge attribution, classification and date precision. Never commit it.

    uv run python scripts/validate_signal_provider.py \\
        --out docs/signals/validation/evidence/first-party.json \\
        --review-out /tmp/signal-review.jsonl  example.com another.example
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import sys
import time
import zlib
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.discovery.robots_policy import RobotsPolicy  # noqa: E402
from app.domain.budget import SignalBudget  # noqa: E402
from app.domain.signal_freshness import CurrencyInput, assess_currency  # noqa: E402
from app.domain.signal_lifecycle import SignalLifecycleStatus  # noqa: E402
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY  # noqa: E402
from app.net.transport import SSRFSafeTransport  # noqa: E402
from app.services.first_party_signals import (  # noqa: E402
    FirstPartyRequest,
    FirstPartySignalProvider,
)
from app.signals import robots_directives  # noqa: E402
from app.utils.domain import is_valid_domain, normalize_domain  # noqa: E402

_ROBOTS_CAP = 512 * 1024


class _Tee(httpx.AsyncByteStream):
    """Passes a response body through unchanged, keeping a copy (robots.txt
    only - nothing else is retained)."""

    def __init__(self, inner: httpx.AsyncByteStream, sink: bytearray) -> None:
        self._inner = inner
        self._sink = sink

    async def __aiter__(self):  # type: ignore[override]
        async for chunk in self._inner:
            if len(self._sink) < _ROBOTS_CAP:
                self._sink.extend(chunk[: _ROBOTS_CAP - len(self._sink)])
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class InstrumentedTransport(httpx.AsyncBaseTransport):
    """The production SSRF-safe transport, plus a pause before each request
    and a metadata log (no bodies, except robots.txt)."""

    def __init__(self, pause: float) -> None:
        self._inner = SSRFSafeTransport()
        self._pause = pause
        self.log: list[dict[str, Any]] = []
        self.robots: dict[str, tuple[int, bytearray, str | None]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(self._pause)
        started = time.monotonic()
        response = await self._inner.handle_async_request(request)
        host = (request.url.host or "").lower()
        path = request.url.path or "/"
        self.log.append(
            {
                "host": host,
                "path": path,
                "query": bool(request.url.query),
                "status": response.status_code,
                "location": bool(response.headers.get("location")),
                "x_robots_tag": [v.lower() for v in response.headers.get_list("x-robots-tag")],
                "content_type": (response.headers.get("content-type") or "").split(";")[0],
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        )
        if path == "/robots.txt" and host not in self.robots:
            sink = bytearray()
            self.robots[host] = (
                response.status_code,
                sink,
                response.headers.get("content-encoding"),
            )
            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                stream=_Tee(response.stream, sink),  # type: ignore[arg-type]
                extensions=response.extensions,
                request=request,
            )
        return response

    async def aclose(self) -> None:
        """Each SafeFetcher closes its transport; this one is shared by the
        provider's fetcher and the discovery fallback's, so it stays open
        until the run is over (close_for_real)."""

    async def close_for_real(self) -> None:
        await self._inner.aclose()


def _robots_text(raw: bytearray, encoding: str | None) -> str:
    data = bytes(raw)
    try:
        if encoding == "gzip":
            data = gzip.decompress(data)
        elif encoding == "deflate":
            data = zlib.decompress(data)
    except (OSError, zlib.error):
        return ""
    return data.decode("utf-8", errors="replace")


def _robots_compliance(transport: InstrumentedTransport) -> dict[str, Any]:
    """Re-checks every request against the robots.txt this run received for
    that host. The homepage request that establishes the site necessarily
    precedes robots.txt and is reported separately."""
    policies: dict[str, RobotsPolicy | None] = {}
    for host, (status, raw, encoding) in transport.robots.items():
        if 200 <= status < 300:
            policies[host] = RobotsPolicy.parse(_robots_text(raw, encoding))
        elif 400 <= status < 500:
            policies[host] = RobotsPolicy.allow_all()
        else:
            policies[host] = None  # unreachable: nothing else may be fetched
    violations: list[str] = []
    before_robots = 0
    robots_seen: set[str] = set()
    for entry in transport.log:
        host, path = entry["host"], entry["path"]
        if path == "/robots.txt":
            robots_seen.add(host)
            continue
        if host not in robots_seen:
            before_robots += 1
            continue
        policy = policies.get(host)
        if policy is None or not policy.is_allowed(path):
            violations.append(f"{host}{path}")
    return {
        "robots_txt": {host: status for host, (status, _, _) in sorted(transport.robots.items())},
        "requests_before_robots_txt": before_robots,
        "violations": len(violations),
        "violation_paths": violations[:10],
    }


def _title_hash(title: str | None) -> str | None:
    return hashlib.sha256(title.encode()).hexdigest()[:12] if title else None


async def validate(domain: str, pause: float, now: datetime) -> tuple[dict, list[dict]]:
    transport = InstrumentedTransport(pause)
    provider = FirstPartySignalProvider(transport=transport)
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY)
    started = time.monotonic()
    try:
        batch = await provider.collect(FirstPartyRequest(domain=domain), budget)
    finally:
        await transport.close_for_real()
    duration = time.monotonic() - started

    log = transport.log
    statuses = Counter(f"{entry['status'] // 100}xx" for entry in log)
    paths = Counter((entry["host"], entry["path"], entry["query"]) for entry in log)
    tagged = [entry for entry in log if entry["x_robots_tag"]]
    skip_tagged = {
        f"https://{e['host']}{e['path']}"
        for e in tagged
        if robots_directives.from_header(e["x_robots_tag"]) & robots_directives.SKIP_DIRECTIVES
    }

    items = batch.items
    published = Counter(
        item.source.published_at.source.value if item.source.published_at else "none"
        for item in items
    )
    examples: list[dict] = []
    review: list[dict] = []
    freshness: Counter[str] = Counter()
    for item in items:
        for candidate in item.candidates:
            currency = assess_currency(
                CurrencyInput(
                    signal_type=candidate.signal_type,
                    lifecycle_status=SignalLifecycleStatus.ACTIVE,
                    evidence_check=candidate.evidence_check,
                    event_date=candidate.event_date,
                    published_at=item.source.published_at,
                ),
                now=now,
            )
            freshness[currency.freshness.value] += 1
            rules = sorted({e.matched_rule for e in candidate.evidence})
            event = candidate.event_date
            examples.append(
                {
                    "signal_type": candidate.signal_type.value,
                    "role": candidate.claim_role.value if candidate.claim_role else None,
                    "rules": rules,
                    "participant_basis": candidate.identity.participant_basis.value,
                    "source_kind": item.source.kind.value,
                    "path": urlsplit(item.source.normalized_url).path,
                    "event_date": {"basis": event.basis.value, "precision": event.precision.value}
                    if event
                    else None,
                    "published_at_source": item.source.published_at.source.value
                    if item.source.published_at
                    else None,
                    "freshness": currency.freshness.value,
                    "title_sha256_12": _title_hash(candidate.title),
                }
            )
            review.append(
                {
                    "domain": domain,
                    "url": item.source.normalized_url,
                    "title": candidate.title,
                    "signal_type": candidate.signal_type.value,
                    "role": candidate.claim_role.value if candidate.claim_role else None,
                    "subject": candidate.claim_subject,
                    "counterparty": candidate.counterparty,
                    "rules": rules,
                    "basis": candidate.identity.participant_basis.value,
                    "excerpts": [e.text for e in candidate.evidence],
                    "event_date": {
                        "start": event.start.isoformat(),
                        "precision": event.precision.value,
                        "basis": event.basis.value,
                        "evidence": event.evidence,
                    }
                    if event
                    else None,
                    "published_at": item.source.published_at.value.isoformat()
                    if item.source.published_at
                    else None,
                    "freshness": currency.freshness.value,
                }
            )

    stats = asdict(batch.stats)
    stats["limits_hit"] = [code.value for code in batch.stats.limits_hit]
    result = {
        "domain": domain,
        "outcome": batch.outcome.value,
        "failure_code": batch.failure_code.value if batch.failure_code else None,
        "duration_s": round(duration, 1),
        "identity": {
            "site": batch.company_identity.site if batch.company_identity else None,
            "names": len(batch.company_identity.names) if batch.company_identity else 0,
        },
        "discovery": {
            "sources_by_kind": dict(Counter(s.kind.value for s in batch.sources)),
            "sources_by_found_via": dict(Counter(s.found_via.value for s in batch.sources)),
            "sources_fetched": sum(s.fetched for s in batch.sources),
            "source_fetch_failures": dict(
                Counter(s.fetch_outcome.value for s in batch.sources if s.fetch_outcome)
            ),
        },
        "items": {
            "observed": len(items),
            "by_kind": dict(Counter(item.source.kind.value for item in items)),
            "with_candidates": sum(bool(item.candidates) for item in items),
            "published_at_source": dict(published),
            "gone": len(batch.gone),
        },
        "candidates": {
            "total": len(examples),
            "by_type": dict(Counter(e["signal_type"] for e in examples)),
            "by_rule": dict(Counter(rule for e in examples for rule in e["rules"])),
            "event_date": dict(
                Counter(
                    f"{e['event_date']['basis']}/{e['event_date']['precision']}"
                    if e["event_date"]
                    else "none"
                    for e in examples
                )
            ),
            "freshness": dict(freshness),
        },
        "network": {
            "requests_on_the_wire": len(log),
            "requests_charged_to_budget": budget.requests_made,
            "provider_reported_requests": batch.stats.requests_made,
            "status_classes": dict(statuses),
            "redirect_responses": sum(300 <= e["status"] < 400 for e in log),
            "repeated_requests": sum(count - 1 for count in paths.values() if count > 1),
            "hosts": sorted({e["host"] for e in log}),
            "x_robots_tag_responses": len(tagged),
            "x_robots_tag_skip_urls_with_items": sum(
                item.source.normalized_url in skip_tagged for item in items
            ),
        },
        "robots": _robots_compliance(transport),
        "stats": stats,
        "examples": examples,
    }
    return result, review


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(ROOT)
    except ValueError:
        return False
    return True


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("domains", nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--review-out", type=Path, required=True)
    parser.add_argument("--pause", type=float, default=1.0)
    args = parser.parse_args()
    if _inside_repo(args.review_out):
        parser.error("--review-out holds page text: it must be outside the repository")
    domains = [normalize_domain(d) for d in args.domains]
    bad = [d for d in domains if not is_valid_domain(d)]
    if bad:
        parser.error(f"not usable domains: {bad}")

    now = datetime.now(UTC)
    results, review = [], []
    for domain in domains:
        print(f"validating {domain} ...", file=sys.stderr, flush=True)
        result, lines = await validate(domain, args.pause, now)
        results.append(result)
        review.extend(lines)
        print(
            f"  {result['outcome']} {result['failure_code'] or ''} "
            f"requests={result['network']['requests_on_the_wire']} "
            f"candidates={result['candidates']['total']} "
            f"robots_violations={result['robots']['violations']}",
            file=sys.stderr,
            flush=True,
        )
    finished = datetime.now(UTC)
    report = {
        "tool": "scripts/validate_signal_provider.py",
        "kind": "automated measurements (no human judgment)",
        "started_at": now.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "policy": {
            "max_total_requests": DEFAULT_SIGNAL_POLICY.max_total_requests,
            "pause_s": args.pause,
        },
        "domains": results,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=False) + "\n")
    args.review_out.write_text("".join(json.dumps(line) + "\n" for line in review))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
