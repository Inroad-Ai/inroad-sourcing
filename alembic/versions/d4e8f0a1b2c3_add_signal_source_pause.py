"""add operator pause state to signal sources

Revision ID: d4e8f0a1b2c3
Revises: 796520d6c692
"""

import sqlalchemy as sa

from alembic import op

revision = "d4e8f0a1b2c3"
down_revision = "1a3baef27e6d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "signal_sources",
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        schema="sourcing",
    )


def downgrade() -> None:
    op.drop_column("signal_sources", "paused_at", schema="sourcing")
