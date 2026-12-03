"""Structural guarantees for PR #8 Stage 1: the people domain and scope
modules are pure - no database, network, Redis, queue, web framework,
settings or service import, at any depth of the app import graph - and
nothing fetches."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

import app

APP_ROOT = Path(app.__file__).parent

PEOPLE_MODULES = sorted(
    [path for path in (APP_ROOT / "domain").glob("people*.py")]
    + [path for path in (APP_ROOT / "people").glob("*.py")]
)

FORBIDDEN_THIRD_PARTY = {
    "aiohttp",
    "anthropic",
    "arq",
    "asyncpg",
    "fastapi",
    "httpcore",
    "httpx",
    "pydantic",
    "pydantic_settings",
    "redis",
    "requests",
    "socket",
    "sqlalchemy",
    "ssl",
    "starlette",
    "urllib3",
    "http",
    "smtplib",
    "dns",
}
FORBIDDEN_APP = (
    "app.api",
    "app.core",
    "app.db",
    "app.jobs",
    "app.llm",
    "app.models",
    "app.net",
    "app.services",
    "app.schemas",
    "app.ats",
    "app.crawl",
    "app.extraction",
    "app.signals",
)


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def _module_path(name: str) -> Path | None:
    parts = name.split(".")
    candidate = APP_ROOT.parent.joinpath(*parts).with_suffix(".py")
    if candidate.exists():
        return candidate
    package = APP_ROOT.parent.joinpath(*parts, "__init__.py")
    return package if package.exists() else None


def _transitive_app_imports(path: Path) -> set[str]:
    seen: set[str] = set()
    stack = [path]
    while stack:
        current = stack.pop()
        for name in _imports(current):
            if name.startswith("app.") and name not in seen:
                seen.add(name)
                module = _module_path(name)
                if module is not None:
                    stack.append(module)
    return seen


def test_the_planned_pure_modules_exist():
    names = {path.relative_to(APP_ROOT).as_posix() for path in PEOPLE_MODULES}
    assert names == {
        "domain/people.py",
        "domain/people_acceptance.py",
        "domain/people_attestation.py",
        "domain/people_budget.py",
        "domain/people_currency.py",
        "domain/people_identity.py",
        "domain/people_keys.py",
        "domain/people_listing.py",
        "domain/people_outcomes.py",
        "domain/people_policy.py",
        "domain/people_retention.py",
        "domain/people_suppression.py",
        "domain/people_titles.py",
        "people/__init__.py",
        "people/assemble.py",
        "people/extract.py",
        "people/pages.py",
        "people/scope.py",
    }


@pytest.mark.parametrize("path", PEOPLE_MODULES, ids=lambda p: p.name)
def test_people_module_imports_no_infrastructure_directly(path):
    top_level = {name.split(".")[0] for name in _imports(path)}
    assert top_level & FORBIDDEN_THIRD_PARTY == set()
    assert "os" not in top_level  # never reads the environment


@pytest.mark.parametrize("path", PEOPLE_MODULES, ids=lambda p: p.name)
def test_people_module_reaches_no_infrastructure_transitively(path):
    reached = _transitive_app_imports(path)
    bad = {name for name in reached if name.startswith(FORBIDDEN_APP)}
    assert bad == set()
    for name in reached:
        module = _module_path(name)
        if module is not None:
            top = {imported.split(".")[0] for imported in _imports(module)}
            assert top & FORBIDDEN_THIRD_PARTY == set(), (path.name, name)


def test_importing_people_modules_loads_no_infrastructure():
    """Runtime check in a clean interpreter: importing every people module
    pulls in no HTTP, database, Redis or queue library."""
    import subprocess

    modules = [
        "app." + path.relative_to(APP_ROOT).with_suffix("").as_posix().replace("/", ".")
        for path in PEOPLE_MODULES
    ]
    modules = [name.removesuffix(".__init__") for name in modules]
    code = (
        "import sys\n"
        + "".join(f"import {name}\n" for name in modules)
        + "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
        + repr(sorted(FORBIDDEN_THIRD_PARTY - {"http", "ssl", "socket"}))
        + ")\nprint(','.join(bad))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=APP_ROOT.parent,
        check=True,
    )
    assert result.stdout.strip() == ""


# Stage 2 adds the people persistence layer; nothing else may depend on
# people code - not research, ATS, PR #7 signals or any other module.
_PEOPLE_PERSISTENCE = (
    "db/people_",
    "models/people_",
    "models/person",
    "models/contact_channel.py",
    "models/__init__.py",
    # Stage 3: the provider, the only people code that touches the network.
    "services/first_party_people.py",
    # Stage 4: orchestration.
    "services/company_people.py",
    # Stage 5: the job, dispatcher, routes and their wiring. settings.py
    # parses the suppression keyring at startup so a bad one refuses to
    # start (it imports the pure keyring parser, nothing else).
    "jobs/collect_company_people.py",
    "services/people_",
    "api/company_people.py",
    "schemas/company_people.py",
    "core/settings.py",
    # Admin reads: run status and row counts only, never a person's fields.
    "db/admin_reads.py",
)


def test_no_existing_module_imports_people_code():
    for path in APP_ROOT.rglob("*.py"):
        relative = path.relative_to(APP_ROOT).as_posix()
        if path in PEOPLE_MODULES or relative.startswith(_PEOPLE_PERSISTENCE):
            continue
        for name in _imports(path):
            assert not name.startswith(("app.people", "app.domain.people")), path
        assert not any(
            name.startswith(("app.db.people_", "app.models.people_", "app.models.person"))
            for name in _imports(path)
        ), path
