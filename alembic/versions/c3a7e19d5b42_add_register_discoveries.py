"""add register_discoveries

Revision ID: c3a7e19d5b42
Revises: b9d4f2a6c8e1
Create Date: 2026-11-28 14:00:00.000000

Raw company leads from public registers (SEC EDGAR, Ireland CRO, Singapore
ACRA, Canada Corporations, Bluesky). Sourcing schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c3a7e19d5b42"
down_revision: Union[str, Sequence[str], None] = "b9d4f2a6c8e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.create_table(
        "register_discoveries",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("company_name", sa.Text(), nullable=False),
        sa.Column("country", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("industry_hint", sa.Text(), nullable=True),
        sa.Column("raw_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "discovered_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "processed", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("domain", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source", "external_id", name="register_discoveries_source_ext_key"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "register_discoveries_processed_source_idx",
        "register_discoveries",
        ["processed", "source"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_index(
        "register_discoveries_processed_source_idx",
        table_name="register_discoveries",
        schema=SCHEMA,
    )
    op.drop_table("register_discoveries", schema=SCHEMA)
