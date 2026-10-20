"""Structural guarantee: provider adapters never reach the network
themselves. All traffic goes through the SafeFetcher they are handed
(app/net is the only place allowed to import an HTTP client)."""

from __future__ import annotations

import ast
from pathlib import Path

import app.ats

FORBIDDEN = {"httpx", "httpcore", "socket", "requests", "aiohttp", "urllib3", "http"}
FORBIDDEN_FROM = {("urllib", "request")}


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            found.add(top)
            if (top, node.names[0].name) in FORBIDDEN_FROM:
                found.add("urllib.request")
            if node.module == "urllib.request":
                found.add("urllib.request")
    return found


def test_ats_package_imports_no_network_libraries():
    root = Path(app.ats.__file__).parent
    offenders = {
        path.name: sorted((_imports(path) & FORBIDDEN) | (_imports(path) & {"urllib.request"}))
        for path in root.glob("*.py")
    }
    assert {name: bad for name, bad in offenders.items() if bad} == {}
