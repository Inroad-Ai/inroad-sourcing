"""Live test of discovery query wording (matching v2 design, section 6.1, F5):
for each wording variant, one Olostep search, its hits parsed and proven
exactly as discovery does (board scans and pages are free; no name searches,
so every Olostep call is a query), and the proven postings' facts written to
a JSON file for scoring against the eval profiles in inroad-api.

Every answer is recorded to the given cassette, and --max-calls is a hard
ceiling across reruns (the cassette keeps the count).

    uv run python scripts/probe_query_wording.py --max-calls 14 \\
        --cassette ~/.inroad-local/validation/olostep-wording.json --out wording.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.settings import settings  # noqa: E402
from app.discovery.company_candidates import _ATS_QUERY, candidate_from_hit  # noqa: E402
from app.domain.company_discovery import Candidate, RejectReason  # noqa: E402
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY  # noqa: E402
from app.domain.olostep import OlostepCallBudget  # noqa: E402
from app.net.fetcher import SafeFetcher  # noqa: E402
from app.net.olostep import OlostepClient  # noqa: E402
from app.services.candidate_proof import CandidateProof, PageReader  # noqa: E402
from app.services.job_ingestion import JobIngestionService  # noqa: E402
from scripts.olostep_cassette import Cassette, client_factory  # noqa: E402

# (case, profile id in inroad-api's eval set, role, query without the ATS hosts)
VARIANTS = [
    ("remote-worldwide", "pakistan-remote-frontend", "Frontend Engineer",
     '"Frontend Engineer" React remote (worldwide OR anywhere OR global)'),
    ("remote-region", "pakistan-remote-frontend", "Frontend Engineer",
     '"Frontend Engineer" React remote (Pakistan OR APAC OR Asia)'),
    ("remote-anywhere-phrase", "pakistan-remote-frontend", "Frontend Engineer",
     '"Frontend Engineer" "work from anywhere"'),
    ("remote-worldwide", "owner-profile", "Full Stack Engineer",
     '"Full Stack Engineer" TypeScript remote (worldwide OR anywhere OR global)'),
    ("remote-region", "owner-profile", "Full Stack Engineer",
     '"Full Stack Engineer" TypeScript remote (Pakistan OR APAC OR Asia)'),
    ("relocation-statement", "europe-relocation-ml", "Machine Learning Engineer",
     '"Machine Learning Engineer" PyTorch ("visa sponsorship" OR "relocation support"'
     ' OR "relocation package")'),
    ("relocation-cities", "europe-relocation-ml", "Machine Learning Engineer",
     '"Machine Learning Engineer" "visa sponsorship" (London OR Berlin OR Amsterdam)'),
    ("relocation-statement", "canada-relocation-devops", "DevOps Engineer",
     '"DevOps Engineer" Kubernetes ("visa sponsorship" OR relocation) Canada'),
    ("relocation-cities", "canada-relocation-devops", "Site Reliability Engineer",
     '"Site Reliability Engineer" ("visa sponsorship" OR relocation) (Toronto OR Vancouver)'),
    ("onsite-one-skill", "lahore-onsite-backend", "Backend Engineer",
     '"Backend Engineer" Python Lahore'),
    ("onsite-no-skill", "lahore-onsite-backend", "Backend Engineer", '"Backend Engineer" Lahore'),
    ("onsite-country", "lahore-onsite-backend", "Software Engineer",
     '"Software Engineer" (Lahore OR Pakistan)'),
    ("onsite-city", "uae-onsite-data", "Data Analyst", '"Data Analyst" Dubai'),
    ("onsite-country", "uae-onsite-data", "Data Analyst",
     '"Data Analyst" ("United Arab Emirates" OR UAE)'),
]  # fmt: skip


async def no_name_search(candidate: Candidate) -> list[str]:
    return []


async def run(max_calls: int, cassette_path: Path) -> list[dict[str, Any]]:
    cassette = Cassette(cassette_path, "record", max_live=max_calls)
    budget = OlostepCallBudget(len(VARIANTS))
    search = client_factory(cassette, OlostepClient)(
        api_key=settings.olostep_api_key.get_secret_value(),
        base_url=settings.olostep_base_url,
        budget=budget,
        timeout_seconds=settings.olostep_timeout_seconds,
    )
    policy = replace(
        DEFAULT_JOB_BOARD_POLICY,
        max_boards=200,
        max_total_requests=600,
        max_concurrent_boards=6,
        overall_timeout_seconds=300.0,
    )
    fetcher = SafeFetcher(policy)

    async def known_board(provider: str, token: str) -> str | None:
        return None

    out: list[dict[str, Any]] = []
    try:
        for case, profile_id, role, query in VARIANTS:
            full = f"{query} {_ATS_QUERY}"
            try:
                hits = await search.search(full)
            except Exception as exc:  # noqa: BLE001 - a refused call ends that variant only
                out.append(
                    {
                        "case": case,
                        "profile": profile_id,
                        "query": query,
                        "error": type(exc).__name__,
                    }
                )
                continue
            parsed = [candidate_from_hit(h, query_index=0, roles=(role,)) for h in hits]
            rejects: dict[str, int] = {}
            candidates = []
            for item in parsed:
                if isinstance(item, RejectReason):
                    rejects[item.value] = rejects.get(item.value, 0) + 1
                else:
                    candidates.append(item)
            proof = CandidateProof(
                scanner=JobIngestionService(policy=policy),
                pages=PageReader(fetcher, policy),
                known_board=known_board,
                name_domains=no_name_search,
            )
            proven: list[dict[str, Any]] = []
            for outcome in await proof.prove(candidates, (role,)):
                if isinstance(outcome, RejectReason):
                    rejects[outcome.value] = rejects.get(outcome.value, 0) + 1
                    continue
                job = outcome.posting
                if job is None:
                    continue
                proven.append(
                    {
                        "domain": outcome.domain,
                        "proof": outcome.resolution.value if outcome.resolution else None,
                        "title": job.title,
                        "url": job.source_url,
                        "locations": list(job.locations),
                        "country": job.country,
                        "workplace_type": job.workplace_type.value if job.workplace_type else None,
                        "description_text": (job.description_text or "")[:20000],
                    }
                )
            out.append(
                {
                    "case": case,
                    "profile": profile_id,
                    "role": role,
                    "query": query,
                    "hits": len(hits),
                    "unreadable_links": sum("google.com/goto" in h.url for h in hits),
                    "rejected": rejects,
                    "proven": proven,
                }
            )
            print(
                f"{case:22} {profile_id:26} hits={len(hits):2} proven={len(proven):2} {rejects}",
                flush=True,
            )
    finally:
        await search.aclose()
        await fetcher.aclose()
    print(f"live Olostep calls in this cassette: {cassette.live_calls}")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--max-calls", type=int, required=True)
    parser.add_argument("--cassette", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not settings.olostep_api_key.get_secret_value():
        print("OLOSTEP_API_KEY is not set")
        return 2
    results = asyncio.run(run(args.max_calls, args.cassette.expanduser()))
    args.out.write_text(json.dumps(results, indent=1))
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
