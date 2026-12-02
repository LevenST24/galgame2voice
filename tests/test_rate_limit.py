"""Tests for the sliding-window rate limiter."""

import httpx
import pytest
from fastapi import Depends, FastAPI, Request

from galgame2voice.security import rate_limit
from galgame2voice.security.auth import require_auth
from galgame2voice.security.rate_limit import RateLimitMiddleware, SlidingWindowCounter


@pytest.fixture(autouse=True)
def _limiter_enabled(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", raising=False)


def _ok_app(handled=None):
    async def app(scope, receive, send):
        if handled is not None:
            handled.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    return app


async def _receive():
    return {"type": "http.request"}


async def _call(mw, ip, path="/api/characters", method="GET", headers=()):
    """Send one request through the middleware and return its status (None if nothing was sent)."""
    statuses = []
    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])
    scope = {"type": "http", "path": path, "method": method, "client": (ip, 1), "headers": list(headers)}
    await mw(scope, _receive, send)
    return statuses[0] if statuses else None


def test_counter_allows_under_limit_and_blocks_over_it():
    counter = SlidingWindowCounter(limit=5)
    assert all(counter.allow(1000.0 + i * 0.1) for i in range(5))
    assert counter.allow(1000.6) is False


def test_window_expiry_restores_budget():
    counter = SlidingWindowCounter(limit=2, window_seconds=10.0)
    assert counter.allow(0.0)
    assert counter.allow(1.0)
    assert counter.allow(2.0) is False
    assert counter.allow(11.5) is True


async def test_disabled_env_passes_through(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    called = []
    async def app(scope, receive, send):
        called.append(scope)
    await _call(RateLimitMiddleware(app), "1.2.3.4", path="/api/config")
    assert called


async def test_portrait_layer_images_do_not_use_the_budget():
    mw = RateLimitMiddleware(_ok_app())
    # A few expression changes in a layered portrait, with blink and mouth frames.
    statuses = [await _call(mw, "127.0.0.1", f"/api/media/portrait/1/layers/main/face_{i}.png") for i in range(150)]
    statuses.append(await _call(mw, "127.0.0.1", "/api/chat/history"))
    assert statuses == [200] * 151


async def test_rejects_after_burst():
    handled = []
    mw = RateLimitMiddleware(_ok_app(handled))
    statuses = [await _call(mw, "9.9.9.9", "/api/chat/stream", "POST") for _ in range(35)]
    assert len(handled) == 30  # protected budget exhausted
    assert 429 in statuses


async def test_reading_chat_history_does_not_block_the_next_message():
    mw = RateLimitMiddleware(_ok_app())
    # Switching quickly between 40 conversations loads each one's history.
    statuses = [await _call(mw, "127.0.0.1", "/api/chat/history") for _ in range(40)]
    statuses.append(await _call(mw, "127.0.0.1", "/api/chat/stream", "POST"))
    assert statuses == [200] * 41


async def test_static_paths_exempt():
    handled = []
    mw = RateLimitMiddleware(_ok_app(handled))
    for _ in range(200):
        await _call(mw, "8.8.8.8", "/static/js/app.js")
    assert len(handled) == 200


async def test_runaway_client_does_not_lock_out_others():
    mw = RateLimitMiddleware(_ok_app())
    # One LAN client loops far past its own per-IP budget.
    results = [await _call(mw, "192.168.1.50") for _ in range(400)]
    assert results.count(200) == 120
    # The PC's own browser must still get through.
    assert await _call(mw, "127.0.0.1") == 200


async def test_global_rejection_does_not_spend_client_budget(monkeypatch):
    monkeypatch.setattr(rate_limit, "_MAX_TRACKED_IPS", 3)
    mw = RateLimitMiddleware(_ok_app())
    # Fill the 240-request global window across 3 clients (80 each < 120 per-IP).
    for ip in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        for _ in range(80):
            assert await _call(mw, ip) == 200
    # Global rejection must not insert a new IP, evict tracked IPs, or spend client budget.
    assert await _call(mw, "10.0.0.4") == 429
    assert set(mw.ip_counters) == {"10.0.0.1", "10.0.0.2", "10.0.0.3"}
    assert await _call(mw, "10.0.0.5", path="/api/chat/stream") == 429
    assert "10.0.0.5" not in mw.protected_counters
    assert await _call(mw, "10.0.0.1") == 429
    assert len(mw.ip_counters["10.0.0.1"].events) == 80


async def test_unverified_lan_requests_do_not_spend_global_budget(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 4)
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 2)
    async def app(scope, receive, send):
        ok = (b"x-ok", b"1") in scope.get("headers", ())
        if ok:
            scope["state"]["auth_verified"] = True
        status = 200 if ok or scope["client"][0] == "127.0.0.1" else 401
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})
    mw = RateLimitMiddleware(app)
    for ip in ("192.168.1.10", "192.168.1.11"):
        assert [await _call(mw, ip) for _ in range(2)] == [401, 401]
    assert await _call(mw, "127.0.0.1") == 200
    assert await _call(mw, "192.168.1.12", headers=[(b"x-ok", b"1")]) == 200


async def test_lan_bearer_token_sets_auth_verified_and_counts_globally(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "lan-secret")
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 1)
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware)
    @app.get("/api/ping", dependencies=[Depends(require_auth)])
    async def ping(request: Request):
        return {"verified": getattr(request.state, "auth_verified", False)}
    headers = {"Authorization": "Bearer lan-secret"}
    transport = httpx.ASGITransport(app=app, client=("10.0.0.9", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/ping")).status_code == 401
        resp = await client.get("/api/ping", headers=headers)
        assert resp.status_code == 200 and resp.json() == {"verified": True}
        assert (await client.get("/api/ping", headers=headers)).status_code == 429
