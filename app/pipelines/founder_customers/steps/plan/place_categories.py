"""Overture Maps place categories a search plan may use (the `primary` ids of
the Overture taxonomy, release 2026-10-21.0, read from
labs.overturemaps.org/web-tools/taxonomy-explorer). A plan's category not in
this set is dropped, because a place search on it would find nothing.

A curated subset, not the whole taxonomy: the kinds of places a founder sells
to. Add an id only after checking it exists in that release."""

from __future__ import annotations

import re

OVERTURE_TAXONOMY_RELEASE = "2026-10-21.0"

PLACE_CATEGORIES: frozenset[str] = frozenset(
    {
        # Food and drink
        "cafe",
        "coffee_shop",
        "coffee_roastery",
        "internet_cafe",
        "restaurant",
        "breakfast_and_brunch_restaurant",
        "pancake_house",
        "waffle_restaurant",
        "bakery",
        "bar",
        # Lodging
        "hotel",
        "motel",
        "inn",
        "bed_and_breakfast",
        "hostel",
        "guest_house",
        # Education
        "school",
        "elementary_school",
        "high_school",
        "private_school",
        "charter_school",
        "montessori_school",
        "preschool",
        "kindergarten",
        "college_university",
        "language_school",
        "vocational_and_technical_school",
        "educational_service",
        "library",
        # Health
        "hospital",
        "medical_service",
        "doctors_office",
        "primary_care_or_general_clinic",
        "urgent_care_clinic",
        "walk_in_clinic",
        "dental_clinic",
        "general_dentistry",
        "pediatric_dentistry",
        "physical_therapy",
        "veterinarian",
        "pharmacy",
        # Vehicles
        "vehicle_dealer",
        "auto_dealer",
        "used_auto_dealer",
        "commercial_vehicle_dealer",
        "motorcycle_dealer",
        "truck_dealer",
        "car_rental_service",
        "automotive_repair",
        "auto_body_shop",
        "auto_detailing",
        "car_wash",
        # Offices and business services
        "coworking_space",
        "shared_office_space",
        "corporate_or_business_office",
        "information_technology_company",
        "software_development",
        "it_service_and_computer_repair",
        "it_consultant",
        "web_designer",
        "marketing_agency",
        "advertising_agency",
        "social_media_agency",
        "accountant",
        "graphic_designer",
        "printing_service",
        "attorney_or_law_firm",
        "real_estate_agent",
        "real_estate_service",
        "employment_agency",
        "financial_service",
        "insurance_agency",
        "business_consulting",
        "architect",
        "interior_design",
        "engineering_service",
        "building_or_construction_service",
        "electrician",
        "plumbing",
        "freight_and_cargo_service",
        "manufacturer",
        "wholesaler",
        # Shops
        "grocery_store",
        "convenience_store",
        "furniture_store",
        "clothing_store",
        # Fitness and beauty
        "gym",
        "fitness_studio",
        "yoga_studio",
        "spa",
        "medical_spa",
        "beauty_salon",
        "hair_salon",
        # Events and community
        "event_venue",
        "exhibition_and_trade_fair_venue",
        "community_center",
        "charity_organization",
        "non_governmental_association",
        "chambers_of_commerce",
    }
)

# "Any office" says nothing about a company's trade.
COMPANY_CATEGORIES: frozenset[str] = PLACE_CATEGORIES - {"corporate_or_business_office"}

# The plain word for a kind of place -> its categories. The narrower word comes
# first: a dental clinic is a dentist before it is a clinic.
_BY_WORD: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"dent(?:al|ists?)", ("dental_clinic", "general_dentistry", "pediatric_dentistry")),
    (r"vets?|veterinar\w+", ("veterinarian",)),
    (r"physio\w*|physical therap\w+", ("physical_therapy",)),
    (r"hospitals?", ("hospital",)),
    (r"pharmac(?:y|ies)|chemists?", ("pharmacy",)),
    (
        r"clinics?|doctors?|gps?|medical (?:cent(?:er|re)s?|practices?)|surger(?:y|ies)",
        (
            "primary_care_or_general_clinic",
            "doctors_office",
            "medical_service",
            "walk_in_clinic",
        ),
    ),
    (r"restaurants?|diners?", ("restaurant", "breakfast_and_brunch_restaurant")),
    (r"caf[eé]s?|coffee", ("cafe", "coffee_shop")),
    (r"baker(?:y|ies)", ("bakery",)),
    (r"hotels?", ("hotel", "motel", "inn")),
    (r"gyms?|fitness", ("gym", "fitness_studio")),
    (r"spas?", ("spa", "medical_spa")),
    (r"hair|barbers?", ("hair_salon",)),
    (r"salons?|beauty", ("beauty_salon", "hair_salon")),
    (r"nurser(?:y|ies)|daycares?|preschools?", ("preschool", "kindergarten")),
    (r"kindergartens?", ("kindergarten", "preschool")),
    (r"schools?", ("school", "private_school", "elementary_school", "high_school")),
    (r"garages?|car repair", ("automotive_repair", "auto_body_shop")),
    (r"law firms?|lawyers?|solicitors?", ("attorney_or_law_firm",)),
    (r"accountants?", ("accountant",)),
    (r"estate agents?|realtors?", ("real_estate_agent",)),
)


def categories_named(name: str) -> list[str]:
    """The categories a type's own name says, or none."""
    for word, categories in _BY_WORD:
        if re.search(rf"\b(?:{word})\b", name, re.IGNORECASE):
            return list(categories)
    return []
