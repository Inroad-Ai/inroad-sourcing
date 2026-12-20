"""A search of the opportunity index, as pure rules: what the caller's request
means for the index. Strict fit to a person (seniority, remote rules per
country, visas) stays in inroad-api's Stage B. Sourcing only drops what can
never fit and never drops on something it does not know: an opening with no
known country stays for a person who works onsite, because the API can read
more of it than the index does."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.pipelines.job_seeker.core.evidence import countries_of, tokens


class PlaceRule(StrEnum):
    # Onsite or hybrid only, home country known: evidence in another country
    # cannot fit. Evidence with no known country stays.
    HOME_ONLY = "home_only"
    # Remote only: an opening known to be onsite or hybrid cannot fit.
    REMOTE_ONLY = "remote_only"
    # Mixed preferences, relocation, or no home country: no place filter.
    ANY = "any"


@dataclass(frozen=True)
class OpportunityQuery:
    # One tuple of words per role: a role matches a title that holds them all.
    role_sets: tuple[tuple[str, ...], ...]
    keywords: tuple[str, ...]
    home_country: str | None
    remote: bool
    onsite: bool
    relocation: bool
    relocation_countries: tuple[str, ...]
    include_early: bool
    limit: int

    @property
    def place_rule(self) -> PlaceRule:
        if self.relocation:
            return PlaceRule.ANY
        if self.onsite and not self.remote and self.home_country:
            return PlaceRule.HOME_ONLY
        if self.remote and not self.onsite:
            return PlaceRule.REMOTE_ONLY
        return PlaceRule.ANY


def build_query(
    *,
    roles: list[str],
    keywords: list[str],
    locations: list[str],
    remote: bool,
    onsite: bool,
    relocation: bool,
    relocation_places: list[str],
    include_early: bool,
    limit: int,
) -> OpportunityQuery:
    role_sets = tuple(t for role in roles if (t := tokens(role)))
    # The last location is the country (the API sends "city, country").
    home = next(iter(countries_of(*reversed(locations))), None)
    return OpportunityQuery(
        role_sets=role_sets,
        keywords=tuple(k for k in keywords if tokens(k)),
        home_country=home,
        remote=remote,
        onsite=onsite,
        relocation=relocation,
        relocation_countries=countries_of(*relocation_places),
        include_early=include_early,
        limit=limit,
    )
