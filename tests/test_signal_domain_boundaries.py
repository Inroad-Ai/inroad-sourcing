"""Structural guarantee: the signal domain modules stay pure - no HTTP
client, database, Redis, queue, validation or LLM library - so they can be
reused and tested without any of them (CLAUDE.md's domain/ rule)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import app.domain

FORBIDDEN = {
    "aiohttp",
    "anthropic",
    "arq",
    "asyncpg",
    "httpcore",
    "httpx",
    "pydantic",
    "redis",
    "requests",
    "socket",
    "sqlalchemy",
    "urllib3",
}

MODULES = [
    "budget.py",
    "signal_freshness.py",
    "signal_lifecycle.py",
    "signal_outcomes.py",
    "signal_policy.py",
    "signals.py",
]


def _top_level_imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return found


@pytest.mark.parametrize("module", MODULES)
def test_signal_domain_module_imports_no_infrastructure(module):
    path = Path(app.domain.__file__).parent / module
    assert _top_level_imports(path) & FORBIDDEN == set()
