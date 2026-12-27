"""Join the industry explore and product read migrations, which both followed
f1b6d3a8c5e2. Changes no table.

Revision ID: b4d8f2a6c9e1
Revises: a3c7e9f1b2d4, d8a3f6c2e941
"""

from typing import Sequence, Union

revision: str = "b4d8f2a6c9e1"
down_revision: Union[str, Sequence[str], None] = ("a3c7e9f1b2d4", "d8a3f6c2e941")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
