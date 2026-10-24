"""Sourcing's arq queue is its own: inroad-api's worker uses arq's default
queue, and a worker that pulls another service's job fails it as an unknown
function."""

from __future__ import annotations

import pytest

from app.core import redis as redis_module
from app.core.settings import Settings, settings
from app.jobs.worker import WorkerSettings

pytestmark = pytest.mark.asyncio


async def test_the_default_queue_is_not_arqs_shared_default(monkeypatch):
    monkeypatch.delenv("ARQ_QUEUE_NAME", raising=False)
    assert Settings(_env_file=None).arq_queue_name == "arq:sourcing"


@pytest.mark.parametrize("name", ["arq:queue", ""])
async def test_the_shared_default_is_refused(monkeypatch, name):
    monkeypatch.setenv("ARQ_QUEUE_NAME", name)
    with pytest.raises(ValueError, match="ARQ_QUEUE_NAME"):
        Settings(_env_file=None)


async def test_the_queue_name_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("ARQ_QUEUE_NAME", "arq:sourcing-local")
    assert Settings(_env_file=None).arq_queue_name == "arq:sourcing-local"


async def test_the_worker_consumes_the_configured_queue():
    assert WorkerSettings.queue_name == settings.arq_queue_name


async def test_the_enqueue_pool_targets_the_configured_queue(monkeypatch):
    seen = {}

    class FakePool:
        async def aclose(self):
            pass

    async def fake_create_pool(redis_settings, **kwargs):
        seen.update(kwargs)
        return FakePool()

    monkeypatch.setattr(redis_module, "create_pool", fake_create_pool)

    await redis_module.startup_redis_pool()
    await redis_module.shutdown_redis_pool()

    assert seen["default_queue_name"] == settings.arq_queue_name == "arq:sourcing"
