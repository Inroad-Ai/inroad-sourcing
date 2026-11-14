"""add investor portfolios

Revision ID: b9d4f2a6c8e1
Revises: a7c3e9f1b5d2
Create Date: 2026-11-14 20:00:00.000000

Companies investors list on their own portfolio pages, read progress per
investor, and a portfolio entry as a funding round's report (inroad-docs
proposals/investor-portfolios-2026-11-14.md). Sourcing schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b9d4f2a6c8e1"
down_revision: Union[str, Sequence[str], None] = "a7c3e9f1b5d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "portfolio_entries",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("investor_slug", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("baseline", sa.Boolean(), nullable=False),
        sa.Column("first_seen_at", _TS, nullable=False),
        sa.Column("last_seen_at", _TS, nullable=False),
        sa.Column("missing_since", _TS, nullable=True),
        sa.Column("gone_at", _TS, nullable=True),
        sa.Column("boards_checked_at", _TS, nullable=True),
        sa.Column("boards_found", sa.Integer(), nullable=True),
        sa.Column("site_domain", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "investor_slug", "domain", name="portfolio_entries_investor_domain_key"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "portfolio_entries_domain_idx", "portfolio_entries", ["domain"], schema=SCHEMA
    )
    op.create_index(
        "portfolio_entries_site_domain_idx", "portfolio_entries", ["site_domain"], schema=SCHEMA
    )
    op.create_index(
        "portfolio_entries_unchecked_idx",
        "portfolio_entries",
        ["first_seen_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("boards_checked_at IS NULL AND gone_at IS NULL"),
    )
    op.create_table(
        "investor_reads",
        sa.Column("investor_slug", sa.Text(), nullable=False),
        sa.Column("first_read_at", _TS, nullable=False),
        sa.Column("last_read_at", _TS, nullable=False),
        sa.Column("last_outcome", sa.Text(), nullable=False),
        sa.Column("last_entries", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("investor_slug"),
        schema=SCHEMA,
    )
    op.alter_column("funding_round_sources", "signal_id", nullable=True, schema=SCHEMA)
    op.add_column(
        "funding_round_sources",
        sa.Column("portfolio_entry_id", sa.UUID(), nullable=True),
        schema=SCHEMA,
    )
    op.create_foreign_key(
        "funding_round_sources_portfolio_entry_id_fkey",
        "funding_round_sources",
        "portfolio_entries",
        ["portfolio_entry_id"],
        ["id"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "funding_round_sources_entry_key",
        "funding_round_sources",
        ["portfolio_entry_id"],
        schema=SCHEMA,
    )
    op.create_check_constraint(
        "funding_round_sources_one_report_check",
        "funding_round_sources",
        "(signal_id IS NULL) <> (portfolio_entry_id IS NULL)",
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_constraint(
        "funding_round_sources_one_report_check", "funding_round_sources", schema=SCHEMA
    )
    op.drop_constraint("funding_round_sources_entry_key", "funding_round_sources", schema=SCHEMA)
    op.drop_constraint(
        "funding_round_sources_portfolio_entry_id_fkey", "funding_round_sources", schema=SCHEMA
    )
    op.drop_column("funding_round_sources", "portfolio_entry_id", schema=SCHEMA)
    op.execute(f"DELETE FROM {SCHEMA}.funding_round_sources WHERE signal_id IS NULL")
    op.alter_column("funding_round_sources", "signal_id", nullable=False, schema=SCHEMA)
    op.drop_table("investor_reads", schema=SCHEMA)
    op.drop_index("portfolio_entries_unchecked_idx", "portfolio_entries", schema=SCHEMA)
    op.drop_index("portfolio_entries_site_domain_idx", "portfolio_entries", schema=SCHEMA)
    op.drop_index("portfolio_entries_domain_idx", "portfolio_entries", schema=SCHEMA)
    op.drop_table("portfolio_entries", schema=SCHEMA)
