"""industry definitions: core, open, communities and courses columns

No industry is inserted here: every industry is created at runtime when a
user asks for it.

Revision ID: d4f8b2c6e1a7
Revises: c3e7a91f5b20
Create Date: 2026-12-22

"""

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


def downgrade() -> None:
    for column in ("courses", "communities", "open", "core"):
        op.drop_column(TABLE, column, schema=SCHEMA)
