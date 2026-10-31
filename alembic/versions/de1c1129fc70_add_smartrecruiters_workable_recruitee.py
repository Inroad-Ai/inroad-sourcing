"""add smartrecruiters, workable and recruitee job board providers

Revision ID: de1c1129fc70
Revises: 1a3baef27e6d
Create Date: 2026-10-31 12:00:00.000000

job_boards_provider_check gains the three new ATS providers. Sourcing
schema only; no data changes.

Downgrade restores the old CHECK, which fails while any board uses a new
provider - such boards and their jobs must be removed deliberately first.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "de1c1129fc70"
down_revision: Union[str, Sequence[str], None] = "1a3baef27e6d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "job_boards"
NAME = "job_boards_provider_check"

_BEFORE = ("greenhouse", "lever", "ashby")
_AFTER = _BEFORE + ("smartrecruiters", "workable", "recruitee")


def _replace_check(values: tuple[str, ...]) -> None:
    op.drop_constraint(NAME, TABLE, schema=SCHEMA, type_="check")
    condition = f"provider in ({', '.join(repr(value) for value in values)})"
    op.create_check_constraint(NAME, TABLE, condition, schema=SCHEMA)


def upgrade() -> None:
    """Upgrade schema."""
    _replace_check(_AFTER)


def downgrade() -> None:
    """Downgrade schema."""
    _replace_check(_BEFORE)
