"""Swap a provider of the shared web pool (app/net/web_access.py) for a fake.
The fake is built as the real client is: build(api_key=, budget=, gate=,
max_attempts=), once per key the pool uses."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.net import web_access


def use_web_client(monkeypatch: Any, build: Any, name: str = "olostep") -> None:
    spec = web_access.PROVIDERS[name]
    monkeypatch.setitem(web_access.PROVIDERS, name, replace(spec, build=build))
