"""add bluesky_intake_state

Revision ID: d8f1b6a24c97
Revises: c3a7e19d5b42
Create Date: 2026-11-28 14:10:00.000000

The Jetstream replay cursor for the Bluesky intake (one row). Sourcing
schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d8f1b6a24c97"
down_revision: Union[str, Sequence[str], None] = "c3a7e19d5b42"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.create_table(
        "bluesky_intake_state",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("cursor", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("bluesky_intake_state", schema=SCHEMA)
