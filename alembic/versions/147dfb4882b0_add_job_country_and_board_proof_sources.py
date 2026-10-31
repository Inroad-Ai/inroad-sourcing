"""add job country and board proof sources

Revision ID: 147dfb4882b0
Revises: de1c1129fc70
Create Date: 2026-10-31 18:00:00.000000

job_postings gains a nullable ISO 3166-1 alpha-2 country, filled by the next
scan of each board. domain_job_boards_discovery_source_check gains the two
proofs company discovery records: board_site_link (the board names the site)
and posting_link (a posting links the site). Sourcing schema only.

Downgrade restores the old CHECK, which fails while any association uses a
new source - such rows must be removed deliberately first.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "147dfb4882b0"
down_revision: Union[str, Sequence[str], None] = "de1c1129fc70"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
CHECK = "domain_job_boards_discovery_source_check"
_BEFORE = ("careers_page_link", "site_link")
_AFTER = _BEFORE + ("board_site_link", "posting_link")


def _replace_check(values: tuple[str, ...]) -> None:
    op.drop_constraint(CHECK, "domain_job_boards", schema=SCHEMA, type_="check")
    condition = f"discovery_source in ({', '.join(repr(value) for value in values)})"
    op.create_check_constraint(CHECK, "domain_job_boards", condition, schema=SCHEMA)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("job_postings", sa.Column("country", sa.Text(), nullable=True), schema=SCHEMA)
    _replace_check(_AFTER)


def downgrade() -> None:
    """Downgrade schema."""
    _replace_check(_BEFORE)
    op.drop_column("job_postings", "country", schema=SCHEMA)
