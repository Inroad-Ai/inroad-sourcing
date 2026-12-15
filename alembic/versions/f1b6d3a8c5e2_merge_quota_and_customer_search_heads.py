"""Join the API quota and customer search migrations, which both followed
a5e2c8b1d37f. Changes no table.

Revision ID: f1b6d3a8c5e2
Revises: a7c3e9f1b2d4, e6a9c3d7f5b1
"""

from typing import Sequence, Union

revision: str = "f1b6d3a8c5e2"
down_revision: Union[str, Sequence[str], None] = ("a7c3e9f1b2d4", "e6a9c3d7f5b1")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
