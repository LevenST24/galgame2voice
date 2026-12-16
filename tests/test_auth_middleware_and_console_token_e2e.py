"""E2E tests for console token authentication middleware and FastAPI dependency."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
import pytest

from galgame2voice.security import auth


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "X-Console-Token", "Content-Type"],
    )

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/static/app.js")
    async def static_asset():
        return {"asset": "app.js"}

    @app.get("/api/protected", dependencies=[Depends(auth.require_auth)])
    async def protected_get():
        return {"ok": True}

    @app.post("/api/protected", dependencies=[Depends(auth.require_auth)])
    async def protected_post():
        return {"updated": True}

    return app


@pytest.fixture
def auth_client(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "secret-console-token-123")
    app = _build_test_app()
    return TestClient(app)


def test_bearer_and_x_console_token_headers_allow_access(auth_client):
    res_bearer = auth_client.get(
        "/api/protected",
        headers={"Authorization": "Bearer secret-console-token-123"},
    )
    assert res_bearer.status_code == 200
    assert res_bearer.json() == {"ok": True}

    res_lowercase = auth_client.get(
        "/api/protected",
        headers={"Authorization": "bearer   secret-console-token-123  "},
    )
    assert res_lowercase.status_code == 200

    res_header = auth_client.get(
        "/api/protected",
        headers={"X-Console-Token": "secret-console-token-123"},
    )
    assert res_header.status_code == 200


def test_cookie_and_query_token_alone_are_rejected(auth_client):
    res_query = auth_client.get("/api/protected?token=secret-console-token-123")
    assert res_query.status_code == 401
    assert res_query.headers.get("www-authenticate") == "Bearer"

    res_cookie = auth_client.get(
        "/api/protected",
        cookies={"console_token": "secret-console-token-123"},
    )
    assert res_cookie.status_code == 401
    assert res_cookie.headers.get("www-authenticate") == "Bearer"


def test_exempt_health_and_static_routes_bypass_auth(auth_client):
    assert auth_client.get("/health").status_code == 200
    assert auth_client.get("/static/app.js").status_code == 200


def test_auth_disabled_vs_enabled_transitions(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "secret-console-token-123")
    client = TestClient(_build_test_app())

    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    assert client.get("/api/protected").status_code == 200

    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "true")
    assert client.get("/api/protected").status_code == 200

    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    assert client.get("/api/protected").status_code == 401

    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "false")
    assert client.get("/api/protected").status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer   "},
        {"Authorization": "Bearer wrong-token"},
        {"X-Console-Token": ""},
        {"X-Console-Token": "wrong-token"},
        {"Authorization": "Bearer " + ("a" * 4096)},
    ],
)
def test_malformed_empty_wrong_and_oversized_tokens_rejected(auth_client, headers):
    res = auth_client.get("/api/protected", headers=headers)
    assert res.status_code == 401
    assert res.headers.get("www-authenticate") == "Bearer"
    assert res.json()["detail"] == "Invalid or missing console token"


@pytest.mark.asyncio
async def test_verify_console_token_falls_back_to_db_when_env_unset(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_CONSOLE_TOKEN", raising=False)
    monkeypatch.setattr(
        "galgame2voice.config.get_settings",
        lambda: SimpleNamespace(console_token=""),
    )

    mock_verify = AsyncMock(return_value=True)
    monkeypatch.setattr(auth.crud, "verify_console_token", mock_verify)

    @asynccontextmanager
    async def fake_get_db():
        yield "fake-conn"

    monkeypatch.setattr(auth, "get_db", fake_get_db)

    assert await auth.verify_console_token("db-token-xyz") is True
    mock_verify.assert_awaited_once_with("fake-conn", "db-token-xyz")
    assert await auth.verify_console_token("") is False


def test_localhost_cors_preflight_behavior(auth_client):
    allowed = auth_client.options(
        "/api/protected",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3000"

    disallowed = auth_client.options(
        "/api/protected",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert disallowed.headers.get("access-control-allow-origin") is None
