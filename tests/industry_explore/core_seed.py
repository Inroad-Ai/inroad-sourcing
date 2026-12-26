"""Industries made up for tests. Production starts with none: every industry
is created at runtime when a user asks for it."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.pipelines.industry_explore.core.industry_list import Industry, SubIndustry

CORE: tuple[Industry, ...] = (
    Industry(
        slug="climate-tech",
        name="Climate tech",
        blurb="Companies cutting emissions, storing energy and adapting to a warmer world.",
        sub_industries=(
            SubIndustry("energy-storage", "Energy storage"),
            SubIndustry("clean-power", "Clean power"),
            SubIndustry("grid-software", "Grid software"),
            SubIndustry("carbon-accounting", "Carbon removal and accounting"),
            SubIndustry("clean-transport", "EV charging and clean transport"),
            SubIndustry("industrial-decarbonisation", "Industrial decarbonisation"),
            SubIndustry("circular-materials", "Recycling and materials"),
            SubIndustry("climate-adaptation", "Climate adaptation"),
        ),
        hint_words=(
            "climate",
            "climate tech",
            "cleantech",
            "clean tech",
            "clean energy",
            "renewable",
            "renewables",
            "solar",
            "wind power",
            "wind energy",
            "energy storage",
            "battery",
            "batteries",
            "hydrogen",
            "geothermal",
            "carbon",
            "decarbonization",
            "emissions",
            "greenhouse",
            "sustainability",
            "sustainable energy",
            "ev charging",
            "electric vehicles",
            "recycling",
            "circular economy",
            "energy efficiency",
            "environmental",
        ),
    ),
    Industry(
        slug="ai-infrastructure",
        name="AI infrastructure",
        blurb="The chips, clouds, data and tools that models are trained, served and checked on.",
        sub_industries=(
            SubIndustry("model-serving", "Model serving and inference"),
            SubIndustry("training-compute", "Training compute and chips"),
            SubIndustry("data-tooling", "Data and labelling"),
            SubIndustry("evaluation", "Evaluation and safety"),
            SubIndustry("ml-platforms", "ML platforms and MLOps"),
            SubIndustry("vector-search", "Vector search and retrieval"),
        ),
        hint_words=(
            "artificial intelligence",
            "machine learning",
            "deep learning",
            "generative ai",
            "ai",
            "llm",
            "llms",
            "mlops",
            "gpu",
            "gpus",
            "inference",
            "vector database",
            "data labeling",
            "data labelling",
            "ai infrastructure",
        ),
    ),
    Industry(
        slug="health-tech",
        name="Health tech",
        blurb="Software and devices for clinics, diagnostics, records and care at home.",
        sub_industries=(
            SubIndustry("clinic-software", "Clinic and practice software"),
            SubIndustry("diagnostics", "Diagnostics"),
            SubIndustry("health-records", "Health records and data"),
            SubIndustry("remote-care", "Telehealth and remote care"),
            SubIndustry("digital-therapeutics", "Digital therapeutics"),
            SubIndustry("medical-devices", "Medical devices"),
        ),
        hint_words=(
            "health tech",
            "healthtech",
            "digital health",
            "healthcare",
            "health care",
            "telehealth",
            "telemedicine",
            "medtech",
            "medical devices",
            "diagnostics",
            "clinic",
            "clinics",
            "ehr",
            "electronic health records",
            "patient",
            "patients",
        ),
    ),
    Industry(
        slug="fintech-mena",
        name="Fintech in MENA",
        blurb="Payments, lending and compliance for the Middle East and North Africa.",
        sub_industries=(
            SubIndustry("payments", "Payments"),
            SubIndustry("lending", "Lending and credit"),
            SubIndustry("compliance", "Compliance and identity"),
            SubIndustry("banking", "Digital banking"),
            SubIndustry("islamic-finance", "Islamic finance"),
            SubIndustry("remittances", "Remittances"),
        ),
        hint_words=(
            "fintech",
            "payments",
            "lending",
            "neobank",
            "digital banking",
            "remittance",
            "remittances",
            "islamic finance",
            "regtech",
            "buy now pay later",
            "bnpl",
        ),
    ),
)
BY_SLUG = {i.slug: i for i in CORE}


def row_values(industry: Industry) -> dict[str, Any]:
    return {
        "slug": industry.slug,
        "name": industry.name,
        "blurb": industry.blurb,
        "sub_industries": [{"slug": s.slug, "name": s.name} for s in industry.sub_industries],
        "hint_words": list(industry.hint_words),
        "asked_as": industry.name.lower(),
        "core": True,
    }


async def store(db: AsyncSession) -> None:
    """Puts the test industries in the test database, as a deployed one would
    hold them after users asked for them."""
    from app.pipelines.industry_explore.db import definitions as definitions_db

    for industry in CORE:
        await definitions_db.create(db, values=row_values(industry))
