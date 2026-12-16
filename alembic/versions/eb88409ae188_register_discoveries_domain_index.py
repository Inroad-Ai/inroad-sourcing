"""register discoveries domain index

Revision ID: eb88409ae188
Revises: f1b6d3a8c5e2
Create Date: 2026-12-15 00:15:00.547005

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "eb88409ae188"
down_revision: Union[str, Sequence[str], None] = "f1b6d3a8c5e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


SCHEMA = "sourcing"
TABLE = "register_discoveries"
NAME = "register_discoveries_domain_idx"


def upgrade() -> None:
    """Upgrade schema. Built CONCURRENTLY: the table holds hundreds of
    thousands of leads and the intakes write to it while this runs."""
    with op.get_context().autocommit_block():
        op.create_index(
            NAME,
            TABLE,
            ["domain"],
            schema=SCHEMA,
            postgresql_where=sa.text("domain IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.get_context().autocommit_block():
        op.drop_index(
            NAME, table_name=TABLE, schema=SCHEMA, postgresql_concurrently=True, if_exists=True
        )
