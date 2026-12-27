"""add industry definitions and label scope

Revision ID: 74aed7ba403f
Revises: b4d8f2a6c9e1
Create Date: 2026-12-19

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "74aed7ba403f"
down_revision: str | Sequence[str] | None = "b4d8f2a6c9e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.create_table(
        "industry_definitions",
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("blurb", sa.Text(), nullable=False),
        sa.Column("sub_industries", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("hint_words", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("asked_as", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "slug ~ '^[a-z0-9][a-z0-9-]{1,59}$'", name="industry_definitions_slug_check"
        ),
        sa.PrimaryKeyConstraint("slug"),
        sa.UniqueConstraint("asked_as"),
        schema=SCHEMA,
    )
    op.add_column(
        "industry_labels",
        sa.Column("scope", sa.Text(), server_default=sa.text("'core'"), nullable=False),
        schema=SCHEMA,
    )
    op.drop_constraint("industry_labels_pkey", "industry_labels", schema=SCHEMA)
    op.create_primary_key(
        "industry_labels_pkey", "industry_labels", ["domain", "scope"], schema=SCHEMA
    )


def downgrade() -> None:
    op.execute(f"DELETE FROM {SCHEMA}.industry_labels WHERE scope <> 'core'")
    op.drop_constraint("industry_labels_pkey", "industry_labels", schema=SCHEMA)
    op.create_primary_key("industry_labels_pkey", "industry_labels", ["domain"], schema=SCHEMA)
    op.drop_column("industry_labels", "scope", schema=SCHEMA)
    op.drop_table("industry_definitions", schema=SCHEMA)
