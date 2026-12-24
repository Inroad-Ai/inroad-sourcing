"""keep the listed industries in industry_definitions

Revision ID: d4f8b2c6e1a7
Revises: c3e7a91f5b20
Create Date: 2026-12-22

"""

# ruff: noqa: E501
import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "d4f8b2c6e1a7"
down_revision: str | Sequence[str] | None = "c3e7a91f5b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sourcing"
TABLE = "industry_definitions"

CORE = json.loads(
    r"""
[
    {
        "slug": "climate-tech",
        "name": "Climate tech",
        "blurb": "Companies cutting emissions, storing energy and adapting to a warmer world.",
        "sub_industries": [
            {
                "slug": "energy-storage",
                "name": "Energy storage"
            },
            {
                "slug": "clean-power",
                "name": "Clean power"
            },
            {
                "slug": "grid-software",
                "name": "Grid software"
            },
            {
                "slug": "carbon-accounting",
                "name": "Carbon removal and accounting"
            },
            {
                "slug": "clean-transport",
                "name": "EV charging and clean transport"
            },
            {
                "slug": "industrial-decarbonisation",
                "name": "Industrial decarbonisation"
            },
            {
                "slug": "circular-materials",
                "name": "Recycling and materials"
            },
            {
                "slug": "climate-adaptation",
                "name": "Climate adaptation"
            }
        ],
        "hint_words": [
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
            "environmental"
        ],
        "open": true,
        "communities": [
            {
                "name": "Work on Climate",
                "url": "https://workonclimate.org",
                "why_join": "A large Slack of people moving into climate work, with channels by role."
            },
            {
                "name": "Climatebase",
                "url": "https://climatebase.org",
                "why_join": "Climate jobs board plus a fellowship for people changing careers."
            },
            {
                "name": "Terra.do",
                "url": "https://www.terra.do",
                "why_join": "Courses and a learner community for getting into climate work."
            },
            {
                "name": "MCJ Collective",
                "url": "https://mcj.vc",
                "why_join": "Members network around climate investors, founders and operators."
            }
        ],
        "courses": []
    },
    {
        "slug": "ai-infrastructure",
        "name": "AI infrastructure",
        "blurb": "The chips, clouds, data and tools that models are trained, served and checked on.",
        "sub_industries": [
            {
                "slug": "model-serving",
                "name": "Model serving and inference"
            },
            {
                "slug": "training-compute",
                "name": "Training compute and chips"
            },
            {
                "slug": "data-tooling",
                "name": "Data and labelling"
            },
            {
                "slug": "evaluation",
                "name": "Evaluation and safety"
            },
            {
                "slug": "ml-platforms",
                "name": "ML platforms and MLOps"
            },
            {
                "slug": "vector-search",
                "name": "Vector search and retrieval"
            }
        ],
        "hint_words": [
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
            "ai infrastructure"
        ],
        "open": true,
        "communities": [
            {
                "name": "MLOps Community",
                "url": "https://mlops.community",
                "why_join": "Slack, meetups and talks on running models in production."
            },
            {
                "name": "Hugging Face",
                "url": "https://huggingface.co",
                "why_join": "Where open models and datasets are shared and discussed."
            },
            {
                "name": "AI Engineer",
                "url": "https://www.ai.engineer",
                "why_join": "Conference and community for engineers building with models."
            },
            {
                "name": "EleutherAI",
                "url": "https://www.eleuther.ai",
                "why_join": "Open research group with a public Discord on training models."
            }
        ],
        "courses": []
    },
    {
        "slug": "fintech-mena",
        "name": "Fintech in MENA",
        "blurb": "Payments, lending and compliance for the Middle East and North Africa.",
        "sub_industries": [
            {
                "slug": "payments",
                "name": "Payments"
            },
            {
                "slug": "lending",
                "name": "Lending and credit"
            },
            {
                "slug": "compliance",
                "name": "Compliance and identity"
            },
            {
                "slug": "banking",
                "name": "Digital banking"
            },
            {
                "slug": "islamic-finance",
                "name": "Islamic finance"
            },
            {
                "slug": "remittances",
                "name": "Remittances"
            }
        ],
        "hint_words": [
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
            "bnpl"
        ],
        "open": true,
        "communities": [
            {
                "name": "Fintech Saudi",
                "url": "https://www.fintechsaudi.com",
                "why_join": "Saudi Central Bank initiative running events and programs for fintechs."
            },
            {
                "name": "Fintech Galaxy",
                "url": "https://fintechgalaxy.com",
                "why_join": "MENA fintech network linking startups, banks and developers."
            },
            {
                "name": "Wamda",
                "url": "https://www.wamda.com",
                "why_join": "News and community on startups across the Arab world."
            },
            {
                "name": "Hub71",
                "url": "https://www.hub71.com",
                "why_join": "Abu Dhabi tech ecosystem with a large fintech startup cohort."
            }
        ],
        "courses": []
    },
    {
        "slug": "developer-tools",
        "name": "Developer tools",
        "blurb": "CI, observability, security and the other tools software teams build with.",
        "sub_industries": [
            {
                "slug": "ci-cd",
                "name": "Build, test and deploy"
            },
            {
                "slug": "observability",
                "name": "Observability"
            },
            {
                "slug": "security",
                "name": "Application security"
            },
            {
                "slug": "databases",
                "name": "Databases and data infrastructure"
            },
            {
                "slug": "apis",
                "name": "APIs and integrations"
            },
            {
                "slug": "coding-tools",
                "name": "Coding tools"
            }
        ],
        "hint_words": [
            "developer tools",
            "developer tool",
            "devtools",
            "devops",
            "developer platform",
            "observability",
            "monitoring",
            "ci/cd",
            "continuous integration",
            "api",
            "apis",
            "sdk",
            "infrastructure as code",
            "application security",
            "devsecops",
            "database",
            "databases",
            "open source"
        ],
        "open": true,
        "communities": [
            {
                "name": "Hacker News",
                "url": "https://news.ycombinator.com",
                "why_join": "Where most developer tools are launched and argued about."
            },
            {
                "name": "Lobsters",
                "url": "https://lobste.rs",
                "why_join": "Smaller, invite-only link site focused on programming."
            },
            {
                "name": "DEV Community",
                "url": "https://dev.to",
                "why_join": "Open blogging community where developers write about their tools."
            },
            {
                "name": "CNCF Community",
                "url": "https://community.cncf.io",
                "why_join": "Meetups and groups around cloud native open source tools."
            }
        ],
        "courses": []
    },
    {
        "slug": "health-tech",
        "name": "Health tech",
        "blurb": "Software and devices for clinics, diagnostics, records and care at home.",
        "sub_industries": [
            {
                "slug": "clinic-software",
                "name": "Clinic and practice software"
            },
            {
                "slug": "diagnostics",
                "name": "Diagnostics"
            },
            {
                "slug": "health-records",
                "name": "Health records and data"
            },
            {
                "slug": "remote-care",
                "name": "Telehealth and remote care"
            },
            {
                "slug": "digital-therapeutics",
                "name": "Digital therapeutics"
            },
            {
                "slug": "medical-devices",
                "name": "Medical devices"
            }
        ],
        "hint_words": [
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
            "patients"
        ],
        "open": true,
        "communities": [
            {
                "name": "Out-Of-Pocket",
                "url": "https://www.outofpocket.health",
                "why_join": "Newsletter, courses and Slack on how US healthcare money works."
            },
            {
                "name": "Rock Health",
                "url": "https://rockhealth.com",
                "why_join": "Digital health research, events and a network of founders."
            },
            {
                "name": "HIMSS",
                "url": "https://www.himss.org",
                "why_join": "Global health IT association with local chapters and events."
            }
        ],
        "courses": []
    },
    {
        "slug": "open-source",
        "name": "Open source companies",
        "blurb": "Companies that build their product in the open and sell hosting, support or extras.",
        "sub_industries": [
            {
                "slug": "infrastructure",
                "name": "Infrastructure"
            },
            {
                "slug": "data",
                "name": "Data and databases"
            },
            {
                "slug": "developer",
                "name": "Developer tools"
            },
            {
                "slug": "ai",
                "name": "AI and ML"
            },
            {
                "slug": "security",
                "name": "Security"
            },
            {
                "slug": "apps",
                "name": "Applications"
            }
        ],
        "hint_words": [
            "open source",
            "open-source",
            "open core",
            "commercial open source",
            "oss"
        ],
        "open": true,
        "communities": [
            {
                "name": "Open Source Initiative",
                "url": "https://opensource.org",
                "why_join": "The body behind open source licences, with member discussions."
            },
            {
                "name": "OpenSSF",
                "url": "https://openssf.org",
                "why_join": "Working groups on open source security, open to anyone."
            },
            {
                "name": "CHAOSS",
                "url": "https://chaoss.community",
                "why_join": "Community measuring the health of open source projects."
            },
            {
                "name": "TODO Group",
                "url": "https://www.todogroup.org",
                "why_join": "Network of company open source program offices."
            }
        ],
        "courses": []
    }
]
"""
)


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column("core", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema=SCHEMA,
    )
    op.add_column(
        TABLE,
        sa.Column("open", sa.Boolean(), nullable=False, server_default=sa.true()),
        schema=SCHEMA,
    )
    op.add_column(
        TABLE,
        sa.Column("communities", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        schema=SCHEMA,
    )
    op.add_column(
        TABLE,
        sa.Column("courses", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        schema=SCHEMA,
    )
    table = sa.table(
        TABLE,
        sa.column("slug", sa.Text()),
        sa.column("name", sa.Text()),
        sa.column("blurb", sa.Text()),
        sa.column("sub_industries", JSONB()),
        sa.column("hint_words", JSONB()),
        sa.column("asked_as", sa.Text()),
        sa.column("core", sa.Boolean()),
        sa.column("open", sa.Boolean()),
        sa.column("communities", JSONB()),
        sa.column("courses", JSONB()),
        schema=SCHEMA,
    )
    for row in CORE:
        op.execute(
            sa.dialects.postgresql.insert(table)
            .values(**row, asked_as=row["name"].lower(), core=True)
            .on_conflict_do_nothing(index_elements=["slug"])
        )


def downgrade() -> None:
    op.execute(sa.text(f"DELETE FROM {SCHEMA}.{TABLE} WHERE core"))
    for column in ("courses", "communities", "open", "core"):
        op.drop_column(TABLE, column, schema=SCHEMA)
