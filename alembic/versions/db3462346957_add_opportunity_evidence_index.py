"""add opportunity evidence index

Revision ID: db3462346957
Revises: d8a3f6c2e941
Create Date: 2026-12-19 17:00:00.000000

The opportunity index for the job seeker journey: one row per piece of
evidence that a company may hire (an opening read from its own board, a
hiring post, fresh funding), and a keyset position per projection. Additive:
nothing existing is changed. Sourcing schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "db3462346957"
down_revision: Union[str, Sequence[str], None] = "d8a3f6c2e941"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
_EMPTY = sa.text("'{}'")


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "opportunity_evidence",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("evidence_type", sa.Text(), nullable=False),
        sa.Column("tier", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("external_ref", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("excerpt", sa.Text(), nullable=True),
        sa.Column(
            "role_tokens", postgresql.ARRAY(sa.Text()), server_default=_EMPTY, nullable=False
        ),
        sa.Column("countries", postgresql.ARRAY(sa.Text()), server_default=_EMPTY, nullable=False),
        sa.Column("locations", postgresql.ARRAY(sa.Text()), server_default=_EMPTY, nullable=False),
        sa.Column("workplace_type", sa.Text(), nullable=True),
        sa.Column("event_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fresh_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'active'"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "evidence_type in ('open_role', 'hiring_post', 'funding')",
            name="opportunity_type_check",
        ),
        sa.CheckConstraint(
            "tier in ('open_role', 'likely_hiring', 'early_signal')", name="opportunity_tier_check"
        ),
        sa.CheckConstraint("status in ('active', 'expired')", name="opportunity_status_check"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source", "external_ref", name="opportunity_evidence_identity_key"),
        schema=SCHEMA,
    )
    op.create_index(
        "opportunity_evidence_domain_idx", "opportunity_evidence", ["domain"], schema=SCHEMA
    )
    op.create_index(
        "opportunity_evidence_role_tokens_idx",
        "opportunity_evidence",
        ["role_tokens"],
        schema=SCHEMA,
        postgresql_using="gin",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "opportunity_evidence_countries_idx",
        "opportunity_evidence",
        ["countries"],
        schema=SCHEMA,
        postgresql_using="gin",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "opportunity_evidence_status_fresh_idx",
        "opportunity_evidence",
        ["status", "fresh_until"],
        schema=SCHEMA,
    )
    op.create_table(
        "opportunity_index_progress",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("position_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("position_id", sa.UUID(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("name"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("opportunity_index_progress", schema=SCHEMA)
    op.drop_index("opportunity_evidence_status_fresh_idx", "opportunity_evidence", schema=SCHEMA)
    op.drop_index("opportunity_evidence_countries_idx", "opportunity_evidence", schema=SCHEMA)
    op.drop_index("opportunity_evidence_role_tokens_idx", "opportunity_evidence", schema=SCHEMA)
    op.drop_index("opportunity_evidence_domain_idx", "opportunity_evidence", schema=SCHEMA)
    op.drop_table("opportunity_evidence", schema=SCHEMA)
