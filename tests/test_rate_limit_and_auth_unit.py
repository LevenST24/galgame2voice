"""Unit tests for galgame2voice.security.rate_limit and galgame2voice.security.auth."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from galgame2voice.security import auth, rate_limit
from galgame2voice.security.rate_limit import (
    RateLimitMiddleware,
    SlidingWindowCounter,
    _evict_oldest,
)


# ---------------------------------------------------------------------------
# SlidingWindowCounter & eviction
# ---------------------------------------------------------------------------


def test_sliding_window_counter_allows_up_to_limit_and_rejects_excess():
    counter = SlidingWindowCounter(limit=3, window_seconds=10.0)
    assert counter.allow(100.0) is True
    assert counter.allow(101.0) is True
    assert counter.allow(102.0) is True
    assert counter.allow(103.0) is False


def test_sliding_window_counter_evicts_expired_events_at_window_boundary():
    counter = SlidingWindowCounter(limit=2, window_seconds=10.0)
    assert counter.allow(100.0) is True
    assert counter.allow(105.0) is True
    # At 109.9, 100.0 is still inside [now - 10, now]
    assert counter.allow(109.9) is False
    # At 110.0, 100.0 is >= 10.0s old and must be evicted
    assert counter.allow(110.0) is True
    assert list(counter.events) == [105.0, 110.0]


def test_evict_oldest_removes_stalest_ip_only():
    c_old = SlidingWindowCounter(limit=5)
    c_old.allow(10.0)
    c_new = SlidingWindowCounter(limit=5)
    c_new.allow(50.0)
    c_empty = SlidingWindowCounter(limit=5)

    counters = {"old": c_old, "new": c_new}
    _evict_oldest(counters)
    assert "old" not in counters
    assert "new" in counters

    counters_with_empty = {"empty": c_empty, "new": c_new}
    _evict_oldest(counters_with_empty)
    assert "empty" not in counters_with_empty
    assert "new" in counters_with_empty


# ---------------------------------------------------------------------------
# RateLimitMiddleware
# ---------------------------------------------------------------------------


def _make_scope(path: str = "/api/ping", method: str = "GET", client: tuple[str, int] | None = ("127.0.0.1", 1234), scope_type: str = "http"):
    scope = {"type": scope_type, "path": path, "method": method}
    if client is not None:
        scope["client"] = client
    return scope


@pytest.mark.asyncio
async def test_rate_limit_middleware_passes_non_http_and_static_paths(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", raising=False)
    monkeypatch.setattr(rate_limit, "get_settings", lambda: SimpleNamespace(rate_limit_disabled=False))

    app = AsyncMock()
    mw = RateLimitMiddleware(app)
    send = AsyncMock()

    await mw(_make_scope(scope_type="websocket"), AsyncMock(), send)
    await mw(_make_scope(path="/static/app.js"), AsyncMock(), send)
    await mw(_make_scope(path="/audio/voice.wav"), AsyncMock(), send)

    assert app.await_count == 3
    assert len(mw.global_counter.events) == 0


@pytest.mark.asyncio
async def test_rate_limit_middleware_disabled_via_env(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "true")
    app = AsyncMock()
    mw = RateLimitMiddleware(app)

    await mw(_make_scope(), AsyncMock(), AsyncMock())
    assert app.await_count == 1
    assert len(mw.global_counter.events) == 0


@pytest.mark.asyncio
async def test_rate_limit_middleware_global_limit_returns_429(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", raising=False)
    monkeypatch.setattr(rate_limit, "get_settings", lambda: SimpleNamespace(rate_limit_disabled=False))
    monkeypatch.setattr(rate_limit, "_DEFAULT_GLOBAL_LIMIT", 2)

    app = AsyncMock()
    mw = RateLimitMiddleware(app)
    send = AsyncMock()

    await mw(_make_scope(client=("1.1.1.1", 1)), AsyncMock(), send)
    await mw(_make_scope(client=("2.2.2.2", 1)), AsyncMock(), send)
    await mw(_make_scope(client=("3.3.3.3", 1)), AsyncMock(), send)

    assert app.await_count == 2
    assert send.await_count == 2
    start_msg = send.await_args_list[0].args[0]
    assert start_msg["status"] == 429
    assert (b"retry-after", b"60") in start_msg["headers"]


@pytest.mark.asyncio
async def test_rate_limit_middleware_protected_vs_normal_routes_and_eviction(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", raising=False)
    monkeypatch.setattr(rate_limit, "get_settings", lambda: SimpleNamespace(rate_limit_disabled=False))
    monkeypatch.setattr(rate_limit, "_PROTECTED_LIMIT", 1)
    monkeypatch.setattr(rate_limit, "_DEFAULT_IP_LIMIT", 2)
    monkeypatch.setattr(rate_limit, "_MAX_TRACKED_IPS", 2)

    app = AsyncMock()
    mw = RateLimitMiddleware(app)
    send = AsyncMock()

    # Protected prefix (/api/chat) uses _PROTECTED_LIMIT=1
    await mw(_make_scope(path="/api/chat", method="POST", client=("10.0.0.1", 1)), AsyncMock(), send)
    await mw(_make_scope(path="/api/chat", method="POST", client=("10.0.0.1", 1)), AsyncMock(), send)
    assert app.await_count == 1
    assert send.await_count == 2

    # Mutating method on /api/config uses protected_counters; GET /api/config uses ip_counters
    await mw(_make_scope(path="/api/config", method="GET", client=("10.0.0.1", 1)), AsyncMock(), send)
    assert app.await_count == 2
    await mw(_make_scope(path="/api/config", method="POST", client=("10.0.0.1", 1)), AsyncMock(), send)
    assert app.await_count == 2  # rejected because protected_counters["10.0.0.1"] is already full

    # Eviction when _MAX_TRACKED_IPS=2 is reached on ip_counters
    await mw(_make_scope(path="/api/ping", client=("10.0.0.2", 1)), AsyncMock(), send)
    await mw(_make_scope(path="/api/ping", client=None), AsyncMock(), send)
    assert len(mw.ip_counters) == 2
    assert "unknown" in mw.ip_counters


# ---------------------------------------------------------------------------
# Auth helpers & dependency
# ---------------------------------------------------------------------------


def test_get_env_console_token_priority_and_fallback(monkeypatch):
    monkeypatch.setenv(auth.ENV_TOKEN_VAR, "  env-secret  ")
    assert auth.get_env_console_token() == "env-secret"

    monkeypatch.delenv(auth.ENV_TOKEN_VAR, raising=False)
    monkeypatch.setattr("galgame2voice.config.get_settings", lambda: SimpleNamespace(console_token="  cfg-secret "))
    assert auth.get_env_console_token() == "cfg-secret"

    monkeypatch.setattr("galgame2voice.config.get_settings", lambda: SimpleNamespace(console_token="   "))
    assert auth.get_env_console_token() is None


def test_is_auth_disabled_env_overrides_settings(monkeypatch):
    monkeypatch.setattr("galgame2voice.config.get_settings", lambda: SimpleNamespace(auth_disabled=True))
    monkeypatch.setenv(auth.AUTH_DISABLED_VAR, "0")
    assert auth.is_auth_disabled() is False

    monkeypatch.setenv(auth.AUTH_DISABLED_VAR, "YES")
    assert auth.is_auth_disabled() is True

    monkeypatch.delenv(auth.AUTH_DISABLED_VAR, raising=False)
    assert auth.is_auth_disabled() is True


@pytest.mark.asyncio
async def test_verify_console_token_env_and_db_paths(monkeypatch):
    assert await auth.verify_console_token("") is False

    monkeypatch.setattr(auth, "get_env_console_token", lambda: "top-secret")
    assert await auth.verify_console_token("top-secret") is True
    assert await auth.verify_console_token("wrong") is False

    monkeypatch.setattr(auth, "get_env_console_token", lambda: None)
    fake_conn = object()

    @asynccontextmanager
    async def fake_get_db():
        yield fake_conn

    db_verify = AsyncMock(return_value=True)
    monkeypatch.setattr(auth, "get_db", fake_get_db)
    monkeypatch.setattr(auth.crud, "verify_console_token", db_verify)

    assert await auth.verify_console_token("db-token") is True
    db_verify.assert_awaited_once_with(fake_conn, "db-token")


def _make_request(headers: dict[str, str]):
    return SimpleNamespace(
        headers=headers,
        method="GET",
        url=SimpleNamespace(path="/api/config"),
        client=SimpleNamespace(host="127.0.0.1"),
        state=SimpleNamespace(),
    )


@pytest.mark.asyncio
async def test_require_auth_accepts_bearer_or_x_console_token_and_rejects_invalid(monkeypatch):
    monkeypatch.setattr(auth, "is_auth_disabled", lambda: True)
    await auth.require_auth(_make_request({}))

    monkeypatch.setattr(auth, "is_auth_disabled", lambda: False)
    monkeypatch.setattr(auth, "verify_console_token", AsyncMock(side_effect=lambda t: t == "valid-tok"))

    await auth.require_auth(_make_request({"authorization": "bearer valid-tok"}))
    await auth.require_auth(_make_request({"x-console-token": "valid-tok"}))

    with pytest.raises(HTTPException) as exc_info:
        await auth.require_auth(_make_request({"authorization": "Bearer wrong-tok"}))
    assert exc_info.value.status_code == 401
    assert exc_info.value.headers == {"WWW-Authenticate": "Bearer"}
