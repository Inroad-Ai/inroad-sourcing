from __future__ import annotations

import pytest

from app.core import redis as redis_module
from app.main import app


async def test_lifespan_opens_and_closes_redis_pool(monkeypatch):
    started = {"count": 0}
    stopped = {"count": 0}

    class FakePool:
        async def aclose(self) -> None:
            stopped["count"] += 1

    async def fake_create_pool(_settings, **_kwargs):
        started["count"] += 1
        return FakePool()

    monkeypatch.setattr(redis_module, "create_pool", fake_create_pool)

    assert redis_module._pool is None

    async with app.router.lifespan_context(app):
        assert started["count"] == 1
        assert redis_module._pool is not None

    assert stopped["count"] == 1
    assert redis_module._pool is None


def test_get_redis_pool_raises_before_startup():
    redis_module._pool = None
    with pytest.raises(RuntimeError, match="not started"):
        redis_module.get_redis_pool()
