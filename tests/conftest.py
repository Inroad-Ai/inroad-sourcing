"""Shared fixtures. No test in this suite talks to a real Postgres or Redis -
dependency checks are monkeypatched per test, so the suite runs offline. A
DATABASE_URL still has to be set (see .env.example / CI env) because
app.core.database builds a SQLAlchemy engine at import time, same as
inroad-api."""

from __future__ import annotations
