"""add place_areas and places

Revision ID: e6a9c3d7f5b1
Revises: d4b8e2f6a1c9
Create Date: 2026-12-12 16:00:00.000000

Local places for customer search: the cities copied from Overture Maps'
free place files, and the businesses in them. Public data and a cache: both
tables can be emptied and read again.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e6a9c3d7f5b1"
down_revision: Union[str, Sequence[str], None] = "d4b8e2f6a1c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "place_areas",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("country", sa.Text(), nullable=False),
        sa.Column("city_key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("latitude", sa.Float(), nullable=False),
        sa.Column("longitude", sa.Float(), nullable=False),
        sa.Column("population", sa.Integer(), nullable=True),
        sa.Column("categories", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "loaded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("country", "city_key", name="place_areas_city_key"),
        schema=SCHEMA,
    )
    op.create_table(
        "places",
        sa.Column("area_id", sa.UUID(), nullable=False),
        sa.Column("overture_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("categories", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("brand", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=True),
        sa.Column("website", sa.Text(), nullable=True),
        sa.Column("site", sa.Text(), nullable=True),
        sa.Column("phone", sa.Text(), nullable=True),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("locality", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["area_id"], [f"{SCHEMA}.place_areas.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("area_id", "overture_id"),
        schema=SCHEMA,
    )
    op.create_index(
        "places_categories_idx", "places", ["categories"], schema=SCHEMA, postgresql_using="gin"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("places_categories_idx", table_name="places", schema=SCHEMA)
    op.drop_table("places", schema=SCHEMA)
    op.drop_table("place_areas", schema=SCHEMA)
