"""The opportunity index's coverage, measured: what it is built from, what it
holds by country and tier, and what a search answers for common roles in
common places. The baseline that every new source is measured against."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.pipelines.job_seeker.core.evidence import FRESH_FOR, EvidenceType, countries_of
from app.pipelines.job_seeker.db import evidence as evidence_db
from app.pipelines.job_seeker.db import inventory as inventory_db
from app.pipelines.job_seeker.schemas.search import OpportunityOut, OpportunityRequest
from app.pipelines.job_seeker.services import search as search_service

ROLES = (
    "Software Engineer",
    "Backend Engineer",
    "Frontend Engineer",
    "Full Stack Engineer",
    "Data Analyst",
    "Data Scientist",
    "Machine Learning Engineer",
    "DevOps Engineer",
    "Product Manager",
    "Product Designer",
)


@dataclass(frozen=True)
class Place:
    label: str
    locations: tuple[str, ...] = ()
    remote: bool = False
    onsite: bool = False


PLACES = (
    Place("Remote", remote=True),
    Place("Pakistan", ("Lahore", "Pakistan"), onsite=True),
    Place("UAE", ("Dubai", "United Arab Emirates"), onsite=True),
    Place("UK", ("London", "United Kingdom"), onsite=True),
    Place("Germany", ("Berlin", "Germany"), onsite=True),
    Place("Netherlands", ("Amsterdam", "Netherlands"), onsite=True),
    Place("US", ("New York", "United States"), onsite=True),
    Place("Canada", ("Toronto", "Canada"), onsite=True),
    Place("Singapore", ("Singapore", "Singapore"), onsite=True),
    Place("India", ("Bengaluru", "India"), onsite=True),
)
# A person is shown a first page of this many companies; fewer is a gap.
ENOUGH = 5
TIERS = ("open_role", "likely_hiring", "early_signal")


async def probe(db: AsyncSession, *, now: datetime) -> list[dict[str, Any]]:
    rows = []
    for place in PLACES:
        for role in ROLES:
            found = await search_service.search(
                db,
                OpportunityRequest(
                    roles=[role],
                    locations=list(place.locations),
                    remote=place.remote,
                    onsite=place.onsite,
                    limit=30,
                ),
                now=now,
            )
            by_tier = {tier: 0 for tier in TIERS}
            for item in found.items:
                by_tier[item.tier.value] += 1
            in_place = sum(1 for item in found.items if _in_place(item, place))
            rows.append(
                {
                    "place": place.label,
                    "role": role,
                    "companies": len(found.items),
                    "in_place": in_place,
                    **by_tier,
                }
            )
    return rows


def _in_place(item: OpportunityOut, place: Place) -> bool:
    """Known to fit the place: a remote search needs evidence that says remote,
    an onsite one evidence in the country. Unknown is not counted."""
    if place.remote:
        return any(e.workplace_type == "remote" for e in item.evidence)
    return any(c in item.countries for c in countries_of(*place.locations))


async def build(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    index = await evidence_db.coverage(db, now=now)
    by_tier = {tier: {"companies": 0, "evidence": 0} for tier in TIERS}
    by_tier.update(await evidence_db.tier_totals(db, now=now))
    return {
        "generated_at": now.isoformat(),
        "upstream": await inventory_db.upstream(
            db, fresh_after=now - FRESH_FOR[EvidenceType.OPEN_ROLE]
        ),
        "index": {
            "by_tier": by_tier,
            "by_country": index,
            "positions": {
                k: v.isoformat() for k, v in (await evidence_db.progress_lag(db)).items()
            },
        },
        "probe": await probe(db, now=now),
    }


def _table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return out


def markdown(report: dict[str, Any]) -> str:
    up = report["upstream"]
    p = up["postings"]
    b = up["boards"]
    lines = [f"# Opportunity index coverage, {report['generated_at'][:16]} UTC", ""]
    lines += ["## Inputs", ""]
    lines += _table(
        ["", "count"],
        [
            ["open postings", p["open"]],
            ["  seen in the last 7 days", p["open_fresh"]],
            ["  on a board with one proven domain", p["open_single_owner"]],
            ["  usable by the index (one owner, last 7 days)", p["open_single_owner_fresh"]],
            ["  on a board with no proven domain", p["open_no_owner"]],
            ["  on a board shared by several domains", p["open_shared_owner"]],
            ["boards", b["boards"]],
            ["boards with a proven domain", b["boards_with_domain"]],
            ["domains with a proven board", b["domains_with_board"]],
            ["probed boards (ats_boards, not proof)", b["probed_boards"]],
        ],
    )
    lines += ["", "Signals:", ""]
    lines += _table(
        ["type", "provider", "status", "count"],
        [[r["signal_type"], r["provider"], r["status"], r["n"]] for r in up["signals"]],
    )
    lines += ["", "Register leads by source:", ""]
    lines += _table(
        ["source", "leads", "with domain", "processed"],
        [
            [r["source"], r["leads"], r["with_domain"], r["processed"]]
            for r in up["leads_by_source"]
        ],
    )
    lines += [
        "",
        "Research runs: " + ", ".join(f"{r['status']} {r['n']}" for r in up["research_runs"]),
    ]
    idx = report["index"]
    lines += ["", "## Index", ""]
    lines += _table(
        ["tier", "companies", "evidence"],
        [[t, v["companies"], v["evidence"]] for t, v in idx["by_tier"].items()],
    )
    countries: dict[str, dict[str, int]] = {}
    for row in idx["by_country"]:
        countries.setdefault(row["country"] or "(unknown)", {})[row["tier"]] = row["companies"]
    ordered = sorted(countries.items(), key=lambda kv: -sum(kv[1].values()))
    lines += ["", "Companies by country (top 25; a company counts once per country):", ""]
    lines += _table(
        ["country", *TIERS],
        [[c, *(v.get(t, 0) for t in TIERS)] for c, v in ordered[:25]],
    )
    lines += [
        "",
        "Projection positions: " + ", ".join(f"{k} {v[:16]}" for k, v in idx["positions"].items()),
    ]
    lines += ["", "## Searches", ""]
    lines += [
        f"Companies a search returns (limit 30), and how many are known to be in the place. "
        f"Fewer than {ENOUGH} is a gap.",
        "",
    ]
    places = list(dict.fromkeys(r["place"] for r in report["probe"]))
    roles = list(dict.fromkeys(r["role"] for r in report["probe"]))
    cell = {(r["place"], r["role"]): r for r in report["probe"]}

    def show(r: dict[str, Any]) -> str:
        mark = "" if r["in_place"] >= ENOUGH else " !"
        return f"{r['companies']}/{r['in_place']}{mark}"

    lines += _table(
        ["role", *places], [[role, *(show(cell[(p, role)]) for p in places)] for role in roles]
    )
    gaps = sum(1 for r in report["probe"] if r["in_place"] < ENOUGH)
    lines += ["", f"Gaps: {gaps} of {len(report['probe'])} searches.", ""]
    return "\n".join(lines)
