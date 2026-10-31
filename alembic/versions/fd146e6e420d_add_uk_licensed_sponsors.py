"""add uk_licensed_sponsors

Revision ID: fd146e6e420d
Revises: 147dfb4882b0
Create Date: 2026-10-31 20:00:00.000000

The UK register of licensed sponsors (workers), replaced whole by the
refresh_uk_sponsor_register cron. Public data under the Open Government
Licence v3.0; organisation names only, no domains. Sourcing schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "fd146e6e420d"
down_revision: Union[str, Sequence[str], None] = "147dfb4882b0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "uk_licensed_sponsors",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("organisation_name", sa.Text(), nullable=False),
        sa.Column("name_keys", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("town", sa.Text(), nullable=True),
        sa.Column("county", sa.Text(), nullable=True),
        sa.Column("type_rating", sa.Text(), nullable=True),
        sa.Column("route", sa.Text(), nullable=True),
        sa.Column("register_date", sa.Date(), nullable=True),
        sa.Column(
            "loaded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index(
        "uk_licensed_sponsors_name_keys_idx",
        "uk_licensed_sponsors",
        ["name_keys"],
        schema=SCHEMA,
        postgresql_using="gin",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("uk_licensed_sponsors_name_keys_idx", "uk_licensed_sponsors", schema=SCHEMA)
    op.drop_table("uk_licensed_sponsors", schema=SCHEMA)
