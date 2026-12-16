"""E2E tests for sliding-window rate limiter ASGI middleware."""

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from galgame2voice.security import rate_limit
from galgame2voice.security.rate_limit import RateLimitMiddleware


def _build_rate_limited_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware)

    @app.get("/api/ping")
    async def ping():
        return {"ok": True}

    @app.get("/api/config")
    async def get_config():
        return {"config": "read"}

    @app.post("/api/config")
    async def post_config():
        return {"config": "written"}

    @app.post("/api/chat")
    async def chat():
        return {"reply": "hi"}

    @app.get("/static/app.js")
    async def static_asset():
        return {"asset": "ok"}

    @app.get("/audio/voice.wav")
    async def audio_asset():
        return {"audio": "ok"}

    return app


@pytest.fixture
def enable_rate_limit(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "0")
    monkeypatch.setattr(
        rate_limit,
        "get_settings",
        lambda: SimpleNamespace(rate_limit_disabled=False),
    )


@pytest.mark.asyncio
async def test_sliding_window_exhaustion_returns_429_and_retry_after(
    enable_rate_limit, monkeypatch
):
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 3)
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 100)

    app = _build_rate_limited_app()
    transport = httpx.ASGITransport(app=app, client=("10.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(3):
            res = await client.get("/api/ping")
            assert res.status_code == 200

        blocked = await client.get("/api/ping")
        assert blocked.status_code == 429
        assert blocked.headers.get("retry-after") == str(int(rate_limit._WINDOW_SECONDS))
        assert blocked.json() == {"detail": "Too Many Requests"}


@pytest.mark.asyncio
async def test_per_client_ip_isolation(enable_rate_limit, monkeypatch):
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 2)
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 100)

    app = _build_rate_limited_app()
    transport_a = httpx.ASGITransport(app=app, client=("10.0.0.10", 1111))
    transport_b = httpx.ASGITransport(app=app, client=("10.0.0.20", 2222))

    async with (
        httpx.AsyncClient(transport=transport_a, base_url="http://test") as client_a,
        httpx.AsyncClient(transport=transport_b, base_url="http://test") as client_b,
    ):
        assert (await client_a.get("/api/ping")).status_code == 200
        assert (await client_a.get("/api/ping")).status_code == 200
        assert (await client_a.get("/api/ping")).status_code == 429

        assert (await client_b.get("/api/ping")).status_code == 200
        assert (await client_b.get("/api/ping")).status_code == 200


@pytest.mark.asyncio
async def test_protected_and_mutating_admin_routes_use_strict_limit(
    enable_rate_limit, monkeypatch
):
    monkeypatch.setattr(rate_limit, "_PROTECTED_LIMIT", 2)
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 10)
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 100)

    app = _build_rate_limited_app()
    transport = httpx.ASGITransport(app=app, client=("10.0.0.30", 3333))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/api/chat")).status_code == 200
        assert (await client.post("/api/config")).status_code == 200
        assert (await client.post("/api/chat")).status_code == 429

        # GET /api/config uses the normal per-IP bucket, not the strict protected bucket
        assert (await client.get("/api/config")).status_code == 200


@pytest.mark.asyncio
async def test_window_expiry_resets_counter(enable_rate_limit, monkeypatch):
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 2)
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 100)

    now = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])

    app = _build_rate_limited_app()
    transport = httpx.ASGITransport(app=app, client=("10.0.0.40", 4444))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/ping")).status_code == 200
        assert (await client.get("/api/ping")).status_code == 200
        assert (await client.get("/api/ping")).status_code == 429

        now[0] += rate_limit._WINDOW_SECONDS + 0.1
        assert (await client.get("/api/ping")).status_code == 200


@pytest.mark.asyncio
async def test_concurrent_burst_safety(enable_rate_limit, monkeypatch):
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 5)
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 100)

    app = _build_rate_limited_app()
    transport = httpx.ASGITransport(app=app, client=("10.0.0.50", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(*[client.get("/api/ping") for _ in range(12)])

    statuses = [r.status_code for r in responses]
    assert statuses.count(200) == 5
    assert statuses.count(429) == 7


@pytest.mark.asyncio
async def test_static_and_audio_routes_bypass_rate_limit(enable_rate_limit, monkeypatch):
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 1)
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 1)

    app = _build_rate_limited_app()
    transport = httpx.ASGITransport(app=app, client=("10.0.0.60", 6666))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(5):
            assert (await client.get("/static/app.js")).status_code == 200
            assert (await client.get("/audio/voice.wav")).status_code == 200


@pytest.mark.asyncio
async def test_disabled_flag_bypasses_rate_limit(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 1)
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 1)

    app = _build_rate_limited_app()
    transport = httpx.ASGITransport(app=app, client=("10.0.0.70", 7777))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(5):
            assert (await client.get("/api/ping")).status_code == 200
