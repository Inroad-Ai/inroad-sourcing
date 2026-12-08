"""The job index as a discovery source: open postings already read from
boards whose owner is proven (job_postings + domain_job_boards). A match
answered from here costs no search and no board scan."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import job_reads
from app.domain.company_discovery import (
    Candidate,
    CandidateSource,
    DiscoveryRequest,
    HitEvidence,
    Resolution,
)
from app.domain.job_board import EmploymentType, NormalizedJob, WorkplaceType
from app.utils.countries import country_code

# Postings not seen on their board for longer are left to the next refresh.
FRESH_FOR = timedelta(hours=24)
# At most half of discovery's proof slots: the index must not crowd out what
# the searches find (2026-10-31: 30 index rows took every slot for a Dubai
# profile and hid the one Dubai match).
MAX_INDEX_CANDIDATES = 12
_WORD = re.compile(r"[a-z0-9+#]+")


async def index_candidates(
    db: AsyncSession, request: DiscoveryRequest, *, now: datetime
) -> list[Candidate]:
    uk_move = _relocating_to_uk(request)
    home = country_code(request.locations[-1]) if request.locations else None
    rows = await job_reads.index_postings(
        db,
        title_terms=[title_terms(role) for role in request.roles],
        seen_since=now - FRESH_FOR,
        prefer_remote=request.remote,
        prefer_location=request.locations[0] if request.locations else None,
        # Someone only relocating is looking abroad, not at home.
        prefer_country="GB" if uk_move and not (request.remote or request.onsite) else home,
        limit=MAX_INDEX_CANDIDATES,
        uk_sponsors_first=uk_move,
        places=place_filter(request, home),
    )
    return [candidate_from_row(row) for row in rows]


def _codes(codes: str) -> frozenset[str]:
    return frozenset(codes.split(" "))


# Relocation regions inroad-api names (its match_discovery._REGION_SEARCH_NAMES),
# with the same countries as its match_fit.
_REGIONS = {
    "europe": _codes(
        "AL AD AT BY BE BA BG HR CY CZ DK EE FI FR DE GR HU IS IE IT LV LI LT LU MT MD MC ME "
        "NL MK NO PL PT RO SM RS SK SI ES SE CH UA GB VA XK"
    ),
    "middle east": _codes("AE SA QA KW BH OM JO LB IL IQ IR SY YE PS EG TR"),
}


def place_filter(request: DiscoveryRequest, home: str | None) -> job_reads.PlaceFilter | None:
    """Where an index posting must be for this person: home (onsite), a
    relocation destination, or remote and open to them. None when anywhere
    goes - a relocation with no destination named - or nothing is known.
    The fit check in inroad-api still has the last word; this only keeps
    postings in Kraków from taking a Dubai profile's slots (2026-11-14)."""
    if request.relocation and not request.relocation_places:
        return None
    countries: set[str] = set()
    names: list[str] = []
    if request.onsite or not (request.remote or request.relocation):
        if home:
            countries.add(home)
        names += list(request.locations)
    if request.relocation:
        for place in request.relocation_places:
            region = _REGIONS.get(place.strip().lower())
            code = country_code(place)
            if region is not None:
                countries |= region
            elif code is not None:
                countries.add(code)
            else:
                return None  # a place this cannot read: not narrowed
            names.append(place)
    if not (countries or names or request.remote):
        return None
    return job_reads.PlaceFilter(
        countries=frozenset(countries), names=tuple(names), remote=request.remote, home=home
    )


def _relocating_to_uk(request: DiscoveryRequest) -> bool:
    """The UK sponsor register is a source only for a move the UK is part
    of: no region named, or the UK or Europe among them."""
    places = {place.lower() for place in request.relocation_places}
    return request.relocation and (not places or bool(places & {"uk", "united kingdom", "europe"}))


def title_terms(role: str) -> list[str]:
    """Every word of the role longer than two characters: "Backend Engineer"
    matches "Senior Backend Engineer", not "Frontend Engineer"."""
    return [word for word in _WORD.findall(role.lower()) if len(word) > 2]


def candidate_from_row(row: job_reads.IndexPostingRow) -> Candidate:
    job = NormalizedJob(
        external_id=row.external_id,
        title=row.title,
        source_url=row.source_url,
        content_hash=row.content_hash,
        locations=tuple(row.locations),
        workplace_type=WorkplaceType(row.workplace_type) if row.workplace_type else None,
        employment_type=EmploymentType(row.employment_type) if row.employment_type else None,
        posted_at=row.posted_at,
        description_text=row.description_text,
        country=row.country,
    )
    return Candidate(
        source=CandidateSource.INDEX,
        company_name=None,
        domain=row.domain,
        resolution=Resolution.KNOWN_BOARD,
        ats_provider=row.provider,
        ats_token=row.board_token,
        ats_region=row.region,
        posting_id=row.external_id,
        role_titles=[row.title],
        evidence=[HitEvidence(url=row.source_url, title=row.title, snippet=None, query_index=-1)],
        posting=job,
        origin="index",
    )
