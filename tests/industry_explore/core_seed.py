"""The core industries as the migration stores them, for tests that need an
Industry without a database. The migration is the one copy of this data."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from app.pipelines.industry_explore.core.industry_list import (
    Community,
    Course,
    Industry,
    SubIndustry,
)

_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "d4f8b2c6e1a7_core_industries_in_database.py"
)


def _rows() -> list[dict[str, Any]]:
    spec = importlib.util.spec_from_file_location("core_industries_migration", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return list(module.CORE)


def _industry(row: dict[str, Any]) -> Industry:
    return Industry(
        slug=row["slug"],
        name=row["name"],
        blurb=row["blurb"],
        sub_industries=tuple(SubIndustry(s["slug"], s["name"]) for s in row["sub_industries"]),
        hint_words=tuple(row["hint_words"]),
        open=row["open"],
        communities=tuple(
            Community(c["name"], c["url"], c["why_join"]) for c in row["communities"]
        ),
        courses=tuple(Course(c["title"], c["url"]) for c in row["courses"]),
    )


CORE: tuple[Industry, ...] = tuple(_industry(r) for r in _rows())
BY_SLUG = {i.slug: i for i in CORE}
