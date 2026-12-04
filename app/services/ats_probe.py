"""Finds out whether a company domain runs a Greenhouse, Lever or Ashby job
board. The slug is guessed from the domain, then each guess is scanned through
the existing adapters. A guess can name another company's board, so a result
here is a hint about hiring, never an ownership claim: nothing is written to
domain_job_boards."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.discovery.scope_policy import registrable_domain
from app.domain.job_board import BoardRef, JobProvider, ScanOutcome
from app.services.job_ingestion import JobIngestionService

PROBED_PROVIDERS = (JobProvider.GREENHOUSE, JobProvider.LEVER, JobProvider.ASHBY)
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}$")


@dataclass(frozen=True)
class AtsProbeResult:
    domain: str
    provider: JobProvider | None = None
    slug: str | None = None
    job_count: int | None = None


def slug_guesses(domain: str) -> list[str]:
    """`acme-ai.com` -> ["acme-ai", "acmeai"]: the name without its TLD, with
    and without hyphens."""
    name = registrable_domain(domain.strip().lower()).split(".")[0]
    guesses = [name, name.replace("-", "")]
    return [g for i, g in enumerate(guesses) if _SLUG.match(g) and g not in guesses[:i]]


async def probe(domain: str, service: JobIngestionService) -> AtsProbeResult:
    refs = [BoardRef(provider=p, token=s) for s in slug_guesses(domain) for p in PROBED_PROVIDERS]
    if not refs:
        return AtsProbeResult(domain=domain)
    scans = await service.scan_boards(refs)
    best: AtsProbeResult | None = None
    for ref, scan in scans.items():
        if scan.outcome is ScanOutcome.FAILED:
            continue
        count = len(scan.jobs)
        if best is None or count > (best.job_count or 0):
            best = AtsProbeResult(domain, ref.provider, ref.token, count)
    return best or AtsProbeResult(domain=domain)
