"""add ats_boards

Revision ID: a5e2c8b1d37f
Revises: d8f1b6a24c97
Create Date: 2026-12-02 10:00:00.000000

The result of the last ATS probe per company domain (one row each). Sourcing
schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a5e2c8b1d37f"
down_revision: Union[str, Sequence[str], None] = "d8f1b6a24c97"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
PROVIDERS = (
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "recruitee",
    "workday",
    "icims",
)


def upgrade() -> None:
    """Upgrade schema."""
    providers = ", ".join(f"'{p}'" for p in PROVIDERS)
    op.create_table(
        "ats_boards",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("slug", sa.Text(), nullable=True),
        sa.Column("job_count", sa.Integer(), nullable=True),
        sa.Column(
            "checked_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            f"provider is null or provider in ({providers})", name="ats_boards_provider_check"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("domain", name="ats_boards_domain_key"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("ats_boards", schema=SCHEMA)
