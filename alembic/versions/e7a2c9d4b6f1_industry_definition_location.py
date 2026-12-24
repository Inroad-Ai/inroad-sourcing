"""industry definitions carry the area they were asked for

Revision ID: e7a2c9d4b6f1
Revises: d4f8b2c6e1a7
Create Date: 2026-12-22

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7a2c9d4b6f1"
down_revision: str | Sequence[str] | None = "d4f8b2c6e1a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.add_column(
        "industry_definitions", sa.Column("location", sa.Text(), nullable=True), schema=SCHEMA
    )


def downgrade() -> None:
    op.drop_column("industry_definitions", "location", schema=SCHEMA)
