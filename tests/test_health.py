from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from app.api import health
from app.main import app


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_health_is_always_ok():
    async with await _client() as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_ok_when_dependencies_reachable(monkeypatch):
    monkeypatch.setattr(health, "ping_database", _ok)
    monkeypatch.setattr(health, "ping_redis", _ok)
    monkeypatch.setattr(health, "_worker_heartbeat", _ok)

    async with await _client() as client:
        response = await client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["dependencies"] == {"postgres": True, "redis": True, "worker": True}


async def test_ready_unavailable_when_postgres_down(monkeypatch):
    monkeypatch.setattr(health, "ping_database", _fail)
    monkeypatch.setattr(health, "ping_redis", _ok)
    monkeypatch.setattr(health, "_worker_heartbeat", _ok)

    async with await _client() as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["dependencies"] == {"postgres": False, "redis": True, "worker": True}


async def test_ready_unavailable_when_redis_down(monkeypatch):
    monkeypatch.setattr(health, "ping_database", _ok)
    monkeypatch.setattr(health, "ping_redis", _fail)
    monkeypatch.setattr(health, "_worker_heartbeat", _ok)

    async with await _client() as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["dependencies"] == {"postgres": True, "redis": False, "worker": True}


async def test_ready_unavailable_when_worker_down(monkeypatch):
    monkeypatch.setattr(health, "ping_database", _ok)
    monkeypatch.setattr(health, "ping_redis", _ok)
    monkeypatch.setattr(health, "_worker_heartbeat", _fail)

    async with await _client() as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["dependencies"] == {"postgres": True, "redis": True, "worker": False}


async def _ok() -> bool:
    return True


async def _fail() -> bool:
    raise ConnectionError("dependency unreachable")
