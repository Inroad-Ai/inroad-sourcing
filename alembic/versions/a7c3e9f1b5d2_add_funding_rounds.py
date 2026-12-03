"""add funding rounds

Revision ID: a7c3e9f1b5d2
Revises: c9e1f3a5b7d2
Create Date: 2026-11-14 14:00:00.000000

The funding index: one row per round, merged from the funding signals that
report it, and how far those signals have been read (inroad-docs
proposals/hiring-intent-2026-11-07.md, section 5a). Sourcing schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3e9f1b5d2"
down_revision: Union[str, Sequence[str], None] = "c9e1f3a5b7d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.create_table(
        "funding_rounds",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("company_name", sa.Text(), nullable=True),
        sa.Column("stage", sa.Text(), nullable=True),
        sa.Column("amount_usd", sa.BigInteger(), nullable=True),
        sa.Column("announced_on", sa.Date(), nullable=False),
        sa.Column("date_basis", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "date_basis in ('event_date', 'publication', 'observed')",
            name="funding_rounds_date_basis_check",
        ),
        sa.CheckConstraint("amount_usd IS NULL OR amount_usd > 0", name="funding_rounds_amount_check"),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index(
        "funding_rounds_announced_idx", "funding_rounds", ["announced_on", "id"], schema=SCHEMA
    )
    op.create_index(
        "funding_rounds_domain_idx", "funding_rounds", ["domain", "announced_on"], schema=SCHEMA
    )
    op.create_table(
        "funding_round_sources",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("round_id", sa.UUID(), nullable=False),
        sa.Column("signal_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["round_id"], [f"{SCHEMA}.funding_rounds.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("signal_id", name="funding_round_sources_signal_key"),
        schema=SCHEMA,
    )
    op.create_index(
        "funding_round_sources_round_idx", "funding_round_sources", ["round_id"], schema=SCHEMA
    )
    op.create_table(
        "funding_index_progress",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("position_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("position_id", sa.UUID(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("name"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("funding_index_progress", schema=SCHEMA)
    op.drop_index("funding_round_sources_round_idx", "funding_round_sources", schema=SCHEMA)
    op.drop_table("funding_round_sources", schema=SCHEMA)
    op.drop_index("funding_rounds_domain_idx", "funding_rounds", schema=SCHEMA)
    op.drop_index("funding_rounds_announced_idx", "funding_rounds", schema=SCHEMA)
    op.drop_table("funding_rounds", schema=SCHEMA)
