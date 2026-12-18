"""
E2E tests: API error payload secret redaction.

Verifies that error responses across routers (401 auth errors, 422 validation
errors, 500 unhandled exceptions, and 503/507 storage errors) never echo back
API keys or console tokens.
"""

from contextlib import closing
import sqlite3

import httpx
import pytest

from galgame2voice.main import create_app


SECRET_API_KEY = "sk-e2e-redaction-secret-api-key-987654"
SECRET_CONSOLE_TOKEN = "e2e-redaction-console-token-123456"


@pytest.fixture
async def redaction_client(monkeypatch, isolate_test_database):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", SECRET_CONSOLE_TOKEN)
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute(
            "INSERT INTO settings (id, console_token) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET console_token = excluded.console_token;",
            (SECRET_CONSOLE_TOKEN,),
        )
    app = create_app()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _assert_no_secrets(resp: httpx.Response) -> None:
    body = resp.text
    assert SECRET_API_KEY not in body, f"API key leaked in {resp.status_code} response: {body[:300]}"
    assert SECRET_CONSOLE_TOKEN not in body, (
        f"Console token leaked in {resp.status_code} response: {body[:300]}"
    )


class TestApiErrorSecretRedaction:
    async def test_401_auth_error_never_leaks_console_token(self, redaction_client):
        for path in ("/api/config", "/api/characters", "/api/chat/sessions", "/api/system/status"):
            resp = await redaction_client.get(path, headers={"Authorization": "Bearer wrong-token"})
            assert resp.status_code == 401
            _assert_no_secrets(resp)

    async def test_422_validation_error_never_leaks_configured_secrets(self, redaction_client):
        headers = {"Authorization": f"Bearer {SECRET_CONSOLE_TOKEN}"}
        for method, path, payload in [
            ("POST", "/api/chat/stream", {}),
        ]:
            resp = await redaction_client.request(method, path, json=payload, headers=headers)
            assert resp.status_code in (400, 422)
            _assert_no_secrets(resp)

    async def test_unhandled_exception_across_routers_redacts_secrets(self, redaction_client, monkeypatch):
        from galgame2voice.database import crud

        async def _boom(*_args, **_kwargs):
            raise RuntimeError(
                f"upstream failure key={SECRET_API_KEY} token={SECRET_CONSOLE_TOKEN}"
            )

        monkeypatch.setattr(crud, "get_settings", _boom)

        headers = {"Authorization": f"Bearer {SECRET_CONSOLE_TOKEN}"}
        for path in ("/api/config",):
            resp = await redaction_client.get(path, headers=headers)
            assert resp.status_code == 500
            data = resp.json()
            assert data.get("detail") == "Internal Server Error"
            _assert_no_secrets(resp)

    async def test_storage_exception_handler_redacts_secrets(self, redaction_client, monkeypatch):
        from galgame2voice.database import crud

        async def _db_boom(*_args, **_kwargs):
            raise sqlite3.OperationalError(
                f"database is locked while using key={SECRET_API_KEY} token={SECRET_CONSOLE_TOKEN}"
            )

        monkeypatch.setattr(crud, "get_settings", _db_boom)
        headers = {"Authorization": f"Bearer {SECRET_CONSOLE_TOKEN}"}
        resp = await redaction_client.get("/api/config", headers=headers)
        assert resp.status_code in (500, 503, 507)
        _assert_no_secrets(resp)
