"""The moving step asks for one news read per watched company per day."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

from app.core.errors import AppError
from app.pipelines.industry_explore.steps.moving import stage as moving


def _state(watched):
    return SimpleNamespace(
        watched=watched, run_date=date(2026, 12, 20), industry=SimpleNamespace(slug="x")
    )


@asynccontextmanager
async def _session():
    yield object()


async def test_one_read_per_watched_company_and_refused_ones_are_skipped(monkeypatch):
    asked = []

    async def start(db, *, caller, domain, request_id):
        asked.append((caller.service, domain, request_id))
        if domain == "bad.io":
            raise AppError("invalid_domain", "no")

    monkeypatch.setattr(moving.signal_api, "start_signal_run", start)
    await moving.MovingStage(_session)._collect_news(_state(["a.io", "bad.io", "b.io"]))
    assert asked == [
        ("industry-explore", "a.io", "industry-news:2026-12-20:a.io"),
        ("industry-explore", "bad.io", "industry-news:2026-12-20:bad.io"),
        ("industry-explore", "b.io", "industry-news:2026-12-20:b.io"),
    ]


async def test_collection_off_stops_asking(monkeypatch):
    asked = []

    async def start(db, *, caller, domain, request_id):
        asked.append(domain)
        raise AppError("signal_collection_disabled", "off", status_code=503)

    monkeypatch.setattr(moving.signal_api, "start_signal_run", start)
    await moving.MovingStage(_session)._collect_news(_state(["a.io", "b.io"]))
    assert asked == ["a.io"]
