"""how a company charges, in its own words

Revision ID: b9f4c2e7a1d8
Revises: a7c2e9d4b1f3
Create Date: 2026-12-28

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b9f4c2e7a1d8"
down_revision: str | Sequence[str] | None = "a7c2e9d4b1f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.add_column(
        "industry_labels",
        sa.Column("charge", sa.Text(), nullable=True),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_column("industry_labels", "charge", schema=SCHEMA)
