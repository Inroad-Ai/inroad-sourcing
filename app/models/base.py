"""Declarative base for sourcing's own tables. Alembic autogenerate targets
this base's metadata. No models exist yet - the first one to land picks up
this base and gets the `sourcing` schema for free."""

from __future__ import annotations

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

SCHEMA = "sourcing"


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA)
