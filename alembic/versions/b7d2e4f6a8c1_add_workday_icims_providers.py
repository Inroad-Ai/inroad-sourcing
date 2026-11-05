"""add workday and icims job board providers

Revision ID: b7d2e4f6a8c1
Revises: a3c5e7f9b1d2
Create Date: 2026-11-05 12:00:00.000000

job_boards_provider_check gains workday and icims. Sourcing schema only; no
data changes. A Workday board stores its data-center shard ("wd5") in the
existing free-text `region` column and "<tenant>/<site>" as its token, so
no column changes are needed.

Downgrade restores the old CHECK, which fails while any board uses a new
provider - such boards and their jobs must be removed deliberately first.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "b7d2e4f6a8c1"
down_revision: Union[str, Sequence[str], None] = "a3c5e7f9b1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "job_boards"
NAME = "job_boards_provider_check"

_BEFORE = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee")
_AFTER = _BEFORE + ("workday", "icims")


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
