"""api quota usage ledger

Revision ID: a7c3e9f1b2d4
Revises: a5e2c8b1d37f
Create Date: 2026-12-10 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7c3e9f1b2d4"
down_revision: str | Sequence[str] | None = "a5e2c8b1d37f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_quota_usage",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("period", sa.Text(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("used", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "period in ('day', 'week', 'month', 'total')", name="api_quota_usage_period_check"
        ),
        sa.CheckConstraint("used >= 0", name="api_quota_usage_used_check"),
        sa.PrimaryKeyConstraint("source", "period", "period_start"),
        schema="sourcing",
    )


def downgrade() -> None:
    op.drop_table("api_quota_usage", schema="sourcing")
