"""E2E tests for settings hot-reload, SQLite persistence, secret masking, and TTS cache CRUD."""

import contextlib
import sqlite3

from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app


def _make_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=create_app()),
        base_url="http://127.0.0.1:8080",
    )


async def test_get_and_post_config_hot_reload_roundtrip():
    async with _make_client() as client:
        initial = await client.get("/api/config")
        assert initial.status_code == 200
        assert initial.json()["status"] == "ok"

        resp = await client.post(
            "/api/config",
            json={
                "speed_factor": 1.25,
                "temperature": 0.85,
                "max_history_messages": 16,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "success"
        assert body["updated_count"] == 3
        assert body["settings"]["speed_factor"] == 1.25
        assert body["settings"]["temperature"] == 0.85
        assert body["settings"]["max_history_messages"] == 16

        reloaded = await client.get("/api/config")
        assert reloaded.status_code == 200
        settings = reloaded.json()["settings"]
        assert settings["speed_factor"] == 1.25
        assert settings["temperature"] == 0.85
        assert settings["max_history_messages"] == 16


async def test_console_token_encrypted_in_db_and_masked_in_get():
    secret = "g2v-super-secret-token-12345"
    async with _make_client() as client:
        resp = await client.post("/api/config", json={"console_token": secret})
        assert resp.status_code == 200
        masked = resp.json()["settings"]["console_token"]
        assert masked != secret
        assert "***" in masked or "••" in masked or len(masked) < len(secret)

        fetched = await client.get("/api/config")
        assert fetched.status_code == 200
        assert fetched.json()["settings"]["console_token"] == masked

    async with get_db() as conn:
        raw = await crud.get_settings_raw(conn)
        assert raw.console_token == secret
        assert await crud.verify_console_token(conn, secret) is True
        assert await crud.verify_console_token(conn, "wrong-token") is False

        db_path = getattr(conn, "_connection", None)
        cursor = await conn.execute("SELECT console_token FROM settings WHERE id = 1;")
        row = await cursor.fetchone()
        assert row is not None
        assert row[0] != secret
        assert db_path is not None or row[0] != ""


async def test_active_provider_switch_reflected_in_get_config():
    async with _make_client() as client:
        resp = await client.post("/api/config", json={"active_provider_id": "openai"})
        assert resp.status_code == 200

        fetched = await client.get("/api/config")
        assert fetched.status_code == 200
        data = fetched.json()
        assert data["settings"]["active_provider_id"] == "openai"
        assert data["active_provider"] is not None
        assert data["active_provider"]["id"] == "openai"


async def test_tts_cache_metadata_crud_and_sqlite_closing(tmp_path):
    db_file = tmp_path / "cache_check.db"
    with contextlib.closing(sqlite3.connect(db_file)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY);")
        conn.execute("INSERT INTO probe (id) VALUES (1);")
        conn.commit()
        row = conn.execute("SELECT id FROM probe WHERE id = 1;").fetchone()
        assert row == (1,)

    async with get_db() as conn:
        await crud.clear_all_tts_cache_entries(conn)
        stats_empty = await crud.get_tts_cache_stats(conn)
        assert stats_empty["total_files"] == 0

        await crud.upsert_tts_cache_entry(
            conn,
            cache_key="k1",
            file_path=str(tmp_path / "k1.wav"),
            file_size=1024,
            voice_profile_id=1,
            text="hello",
            clean_text="hello",
            params_hash="p1",
        )
        entry = await crud.get_tts_cache_entry(conn, "k1")
        assert entry is not None
        assert entry.cache_key == "k1"
        assert entry.file_size == 1024

        await crud.batch_touch_tts_cache_entries(conn, {"k1": 1})
        stats = await crud.get_tts_cache_stats(conn)
        assert stats["total_files"] == 1
        assert stats["total_size_bytes"] == 1024

        await crud.delete_tts_cache_entry(conn, "k1")
        assert await crud.get_tts_cache_entry(conn, "k1") is None
