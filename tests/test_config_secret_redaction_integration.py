"""Integration tests for config secret redaction and provider encryption-at-rest."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from galgame2voice.database.crud_modules import providers as providers_crud
from galgame2voice.database.models import ProviderCreate, ProviderUpdate
from galgame2voice.database.session import init_db
from galgame2voice.routers import config as config_router
from galgame2voice.security import crypto


@pytest.fixture
def isolated_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Provide an isolated SQLite database and deterministic fallback crypto key."""
    monkeypatch.delenv("GALGAME2VOICE_SECRET_KEY", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_MASTER_KEY", raising=False)
    monkeypatch.setattr(crypto, "_HAS_DPAPI", False)
    with crypto._FALLBACK_KEY_CACHE_LOCK:
        crypto._FALLBACK_KEY_CACHE.clear()

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "galgame2voice.db"

    monkeypatch.setattr(
        "galgame2voice.config.get_settings",
        lambda: SimpleNamespace(
            data_dir=data_dir,
            project_root=tmp_path,
            privacy_mode=False,
        ),
    )

    @contextlib.asynccontextmanager
    async def _test_get_db():
        async with aiosqlite.connect(db_path) as conn:
            conn.row_factory = aiosqlite.Row
            yield conn

    monkeypatch.setattr(config_router, "get_db", _test_get_db)
    return db_path


@pytest.mark.asyncio
async def test_provider_secret_encrypted_at_rest_and_redacted(isolated_db: Path) -> None:
    await init_db(isolated_db)
    secret_key = "sk-provider-secret-9876543210"
    secret_header = "Bearer super-secret-token-1234"

    async with aiosqlite.connect(isolated_db) as conn:
        created = await providers_crud.create_provider(
            conn,
            ProviderCreate(
                id="openai-test",
                name="OpenAI Test",
                api_base_url="https://api.openai.com/v1",
                api_key=secret_key,
                chat_model="gpt-4o",
                stt_model="whisper-1",
                is_active=True,
                custom_headers={"Authorization": secret_header, "X-Custom": "plain-value"},
            ),
        )

        assert created.api_key == "sk-****3210"
        assert secret_key not in created.api_key
        assert created.custom_headers["X-Custom"] == "plain-value"
        assert "****" in created.custom_headers["Authorization"]
        assert secret_header not in created.custom_headers["Authorization"]

        listed = await providers_crud.list_providers(conn, mask=True)
        assert len(listed) >= 1
        match = next(p for p in listed if p.id == "openai-test")
        assert match.api_key == "sk-****3210"

        raw = await providers_crud.get_provider_raw(conn, "openai-test")
        assert raw is not None
        assert raw.api_key == secret_key

    # Verify raw SQLite storage is encrypted at rest
    with contextlib.closing(sqlite3.connect(isolated_db)) as raw_conn:
        row = raw_conn.execute("SELECT api_key FROM providers WHERE id = ?", ("openai-test",)).fetchone()
        assert row is not None
        stored_api_key = row[0]
        assert crypto.is_encrypted_secret(stored_api_key)
        assert secret_key not in stored_api_key


@pytest.mark.asyncio
async def test_provider_update_preserves_masked_secrets_and_rotates_cleanly(isolated_db: Path) -> None:
    await init_db(isolated_db)
    initial_key = "sk-initial-key-11112222"
    rotated_key = "sk-rotated-key-33334444"

    async with aiosqlite.connect(isolated_db) as conn:
        await providers_crud.create_provider(
            conn,
            ProviderCreate(
                id="rot-test",
                name="Rotation Test",
                api_base_url="https://api.example.com/v1",
                api_key=initial_key,
                chat_model="gpt-4o",
                stt_model="whisper-1",
                is_active=True,
                custom_headers={"X-Api-Key": "header-secret-abcd"},
            ),
        )

        # Updating with masked values must NOT overwrite stored secrets
        updated = await providers_crud.update_provider(
            conn,
            "rot-test",
            ProviderUpdate(
                name="Rotation Test Renamed",
                api_key="sk-****2222",
                custom_headers={"X-Api-Key": "hea****abcd", "X-Trace": "enabled"},
            ),
        )
        assert updated is not None
        assert updated.name == "Rotation Test Renamed"

        raw_after_masked = await providers_crud.get_provider_raw(conn, "rot-test")
        assert raw_after_masked is not None
        assert raw_after_masked.api_key == initial_key
        assert raw_after_masked.custom_headers["X-Api-Key"] == "header-secret-abcd"
        assert raw_after_masked.custom_headers["X-Trace"] == "enabled"

        # Rotate API key
        await providers_crud.update_provider(conn, "rot-test", ProviderUpdate(api_key=rotated_key))
        raw_after_rotate = await providers_crud.get_provider_raw(conn, "rot-test")
        assert raw_after_rotate is not None
        assert raw_after_rotate.api_key == rotated_key

        # Clear API key
        cleared = await providers_crud.clear_provider_api_key(conn, "rot-test")
        assert cleared is True
        raw_after_clear = await providers_crud.get_provider_raw(conn, "rot-test")
        assert raw_after_clear is not None
        assert raw_after_clear.api_key == ""


@pytest.mark.asyncio
async def test_config_get_masks_keys_and_post_preserves_provider_secret(
    isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await init_db(isolated_db)
    secret_key = "sk-config-endpoint-secret-5678"

    async with aiosqlite.connect(isolated_db) as conn:
        await providers_crud.create_provider(
            conn,
            ProviderCreate(
                id="cfg-provider",
                name="Config Provider",
                api_base_url="https://api.openai.com/v1",
                api_key=secret_key,
                chat_model="gpt-4o",
                stt_model="whisper-1",
                is_active=True,
            ),
        )

    async def _noop_sovits(_url: str | None) -> None:
        return None

    monkeypatch.setattr(config_router, "_apply_sovits_url_update", _noop_sovits)
    monkeypatch.setattr(config_router, "_sync_precision_cache", lambda *args, **kwargs: None)

    app = FastAPI()
    app.include_router(config_router.router)
    client = TestClient(app)

    resp_get = client.get("/api/config")
    assert resp_get.status_code == 200
    body = resp_get.json()
    assert body["active_provider"]["api_key"] == "sk-****5678"
    assert secret_key not in resp_get.text

    # Update unrelated setting via POST /api/config
    resp_post = client.post("/api/config", json={"settings": {"tts_speed": 1.25}})
    assert resp_post.status_code == 200
    assert resp_post.json()["status"] == "success"

    # Active provider's encrypted API key must remain intact
    async with aiosqlite.connect(isolated_db) as conn:
        raw = await providers_crud.get_provider_raw(conn, "cfg-provider")
        assert raw is not None
        assert raw.api_key == secret_key
