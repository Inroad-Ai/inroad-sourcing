"""add industry news hits

Revision ID: c3e7a91f5b20
Revises: 74aed7ba403f
Create Date: 2026-12-20

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c3e7a91f5b20"
down_revision: str | Sequence[str] | None = "74aed7ba403f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sourcing"


def upgrade() -> None:
    op.create_table(
        "industry_news_hits",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("industry_slug", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("happened_on", sa.Date(), nullable=False),
        sa.Column("dated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column(
            "found_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("industry_slug", "url", name="industry_news_hits_url_key"),
        sa.CheckConstraint(
            "kind IN ('funding', 'launch', 'hiring', 'other')", name="industry_news_hits_kind_check"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_industry_news_hits_industry_slug",
        "industry_news_hits",
        ["industry_slug"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_index("ix_industry_news_hits_industry_slug", "industry_news_hits", schema=SCHEMA)
    op.drop_table("industry_news_hits", schema=SCHEMA)
