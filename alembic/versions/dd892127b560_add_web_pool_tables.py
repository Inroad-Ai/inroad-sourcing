"""add web pool tables

Revision ID: dd892127b560
Revises: db3462346957
Create Date: 2026-12-22 01:47:01.273248

"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'dd892127b560'
down_revision: Union[str, Sequence[str], None] = 'db3462346957'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "web_pages",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("url", name="web_pages_url_key"),
        schema="sourcing",
    )
    op.create_index("web_pages_domain_idx", "web_pages", ["domain"], schema="sourcing")
    op.create_table(
        "web_findings",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=True),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("page_url", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("kind IN ('company', 'fact')", name="web_findings_kind_check"),
        sa.UniqueConstraint("kind", "name", "page_url", name="web_findings_once_key"),
        schema="sourcing",
    )
    op.create_index("web_findings_domain_idx", "web_findings", ["domain"], schema="sourcing")


def downgrade() -> None:
    op.drop_table("web_findings", schema="sourcing")
    op.drop_table("web_pages", schema="sourcing")
