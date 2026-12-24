"""words the model matched to an industry we have

Revision ID: f3c8a1d9e2b4
Revises: e7a2c9d4b6f1
Create Date: 2026-12-24

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f3c8a1d9e2b4"
down_revision: str | Sequence[str] | None = "e7a2c9d4b6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.create_table(
        "industry_aliases",
        sa.Column("words", sa.Text(), primary_key=True),
        sa.Column(
            "slug",
            sa.Text(),
            sa.ForeignKey(f"{SCHEMA}.industry_definitions.slug", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("industry_aliases", schema=SCHEMA)
