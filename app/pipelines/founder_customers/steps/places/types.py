"""Local places read from Overture Maps (customer search). Pure types
and the rule for how far around a city centre to look."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

# Overture's places are CDLA-Permissive-2.0, with some Apache-2.0 and CC0
# records; show this credit where the data is shown.
ATTRIBUTION = "Overture Maps Foundation, overturemaps.org"

KM_PER_DEGREE = 111.32
# (population up to, radius in km). Overture has no border for some cities
# (London), but has a centre and a population for them.
_RADII = ((100_000, 5.0), (500_000, 8.0), (1_500_000, 10.0))
_LARGEST_RADIUS_KM = 15.0


def radius_km(population: int | None) -> float:
    if population is None:
        return _RADII[0][1]
    for up_to, km in _RADII:
        if population <= up_to:
            return km
    return _LARGEST_RADIUS_KM


@dataclass(frozen=True)
class CityCentre:
    name: str
    country: str
    latitude: float
    longitude: float
    population: int | None = None


@dataclass(frozen=True)
class OverturePlace:
    id: str
    name: str
    category: str
    # The category and every broader one above it, so a search for
    # "dental_clinic" also finds a "general_dentistry".
    categories: tuple[str, ...]
    confidence: float
    brand: str | None = None
    # "open", "temporarily_closed", "permanently_closed" or unknown.
    status: str | None = None
    website: str | None = None
    phone: str | None = None
    address: str | None = None
    locality: str | None = None


class OvertureError(Exception):
    """Overture could not be read. `code` is safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class PlaceReader(Protocol):
    async def city(self, name: str, countries: Sequence[str]) -> CityCentre | None: ...

    async def places(
        self, centre: CityCentre, categories: Sequence[str]
    ) -> list[OverturePlace]: ...
