"""Declarative base for sourcing's own tables. Alembic autogenerate targets
this base's metadata."""

from __future__ import annotations

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

SCHEMA = "sourcing"


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA)


def in_list(column: str, values: tuple[str, ...]) -> str:
    """Renders a CHECK constraint's `column IN (...)` clause."""
    joined = ", ".join(f"'{value}'" for value in values)
    return f"{column} in ({joined})"
