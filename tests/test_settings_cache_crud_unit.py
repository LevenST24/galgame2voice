"""Unit tests for galgame2voice.database.crud_modules.settings_cache."""

from __future__ import annotations

import aiosqlite
import pytest

from galgame2voice.database.crud_modules.settings_cache import (
    batch_touch_tts_cache_entries,
    clear_all_tts_cache_entries,
    delete_tts_cache_entry,
    get_oldest_tts_cache_entries,
    get_settings,
    get_settings_raw,
    get_tts_cache_entry,
    get_tts_cache_stats,
    insert_token_metric,
    update_settings,
    upsert_tts_cache_entry,
    verify_console_token,
)
from galgame2voice.database.migrations import init_schema_and_seeds
from galgame2voice.database.models import SettingsUpdate
from galgame2voice.security.crypto import encrypt_secret


@pytest.fixture
async def db_conn():
    """In-memory SQLite connection with schema and seeds initialized."""
    async with aiosqlite.connect(":memory:") as conn:
        await init_schema_and_seeds(conn)
        yield conn


@pytest.mark.asyncio
async def test_get_settings_raw_seeds_empty_table() -> None:
    async with aiosqlite.connect(":memory:") as conn:
        raw = await get_settings_raw(conn)
        assert raw.id == 1
        assert raw.active_provider_id


@pytest.mark.asyncio
async def test_get_settings_raw_kv_fallback_and_missing_table() -> None:
    async with aiosqlite.connect(":memory:") as conn:
        await conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);")
        await conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?), (?, ?), (?, ?);",
            (
                "active_provider_id",
                "openai",
                "max_history_messages",
                "25",
                "console_token",
                encrypt_secret("secret-kv"),
            ),
        )
        raw = await get_settings_raw(conn)
        assert raw.active_provider_id == "openai"
        assert raw.max_history_messages == 25
        assert raw.console_token == "secret-kv"

    async with aiosqlite.connect(":memory:") as empty_conn:
        # No tables at all -> both column and KV queries fail -> default SettingsInDB
        await empty_conn.execute("CREATE TABLE dummy (id INTEGER);")
        # Drop nothing, just ensure settings table doesn't exist by mocking?
        # Actually get_settings_raw seeds if SELECT * FROM settings WHERE id = 1 returns no row,
        # but if settings table exists with wrong schema it falls back to KV, and if KV fails it returns default.
        await empty_conn.execute("CREATE TABLE settings (bad_col TEXT);")
        fallback = await get_settings_raw(empty_conn)
        assert fallback.id == 1


@pytest.mark.asyncio
async def test_get_settings_masking_and_update_settings(db_conn: aiosqlite.Connection) -> None:
    await update_settings(
        db_conn,
        SettingsUpdate(
            console_token="  my-secret-token-1234  ",
            allow_private_llm_endpoints=True,
            stt_engine=None,
            max_history_messages=15,
        ),
    )
    masked = await get_settings(db_conn, mask=True)
    unmasked = await get_settings(db_conn, mask=False)
    assert masked.console_token != "my-secret-token-1234"
    assert "*" in masked.console_token
    assert unmasked.console_token == "my-secret-token-1234"
    assert unmasked.allow_private_llm_endpoints is True
    assert unmasked.stt_engine == "browser"
    assert unmasked.max_history_messages == 15

    # Masked token update should be ignored; whitespace-only clears token
    await update_settings(db_conn, SettingsUpdate(console_token=masked.console_token))
    assert (await get_settings(db_conn, mask=False)).console_token == "my-secret-token-1234"

    await update_settings(db_conn, SettingsUpdate(console_token="   "))
    assert (await get_settings(db_conn, mask=False)).console_token == ""


@pytest.mark.asyncio
async def test_update_settings_rejects_unsupported_columns(db_conn: aiosqlite.Connection) -> None:
    from types import SimpleNamespace

    bad = SimpleNamespace(model_dump=lambda exclude_unset=True: {"unknown_col": "evil"})
    with pytest.raises(ValueError, match="Unsupported settings update columns"):
        await update_settings(db_conn, bad)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_update_settings_provider_and_voice_profile(
    db_conn: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = []

    async def fake_invalidate(conn: aiosqlite.Connection) -> None:
        called.append(True)

    monkeypatch.setattr(
        "galgame2voice.database.crud_modules.voice_profiles.invalidate_profiles_after_commit",
        fake_invalidate,
    )
    await update_settings(
        db_conn,
        SettingsUpdate(active_provider_id="deepseek", active_voice_profile_id=1),
    )
    assert called == [True]
    cursor = await db_conn.execute("SELECT is_active FROM providers WHERE id = 'deepseek';")
    row = await cursor.fetchone()
    assert row is not None and row[0] == 1


@pytest.mark.asyncio
async def test_verify_console_token_edge_cases(db_conn: aiosqlite.Connection) -> None:
    assert await verify_console_token(db_conn, "") is False
    # Initially empty stored token
    assert await verify_console_token(db_conn, "anything") is False

    await update_settings(db_conn, SettingsUpdate(console_token="口令-token-α"))
    assert await verify_console_token(db_conn, "口令-token-α") is True
    assert await verify_console_token(db_conn, "口令-token-β") is False

    await db_conn.execute("DELETE FROM settings WHERE id = 1;")
    assert await verify_console_token(db_conn, "口令-token-α") is False


@pytest.mark.asyncio
async def test_tts_cache_crud_and_stats(db_conn: aiosqlite.Connection) -> None:
    empty_stats = await get_tts_cache_stats(db_conn)
    assert empty_stats == {
        "total_files": 0,
        "total_size_bytes": 0,
        "total_size_mb": 0.0,
        "total_hits": 0,
    }
    assert await get_tts_cache_entry(db_conn, "missing") is None
    assert await delete_tts_cache_entry(db_conn, "missing") is False

    entry1 = await upsert_tts_cache_entry(
        db_conn,
        cache_key="k1",
        text="hello",
        clean_text="hello",
        voice_profile_id=None,
        params_hash="h1",
        file_path="/tmp/k1.wav",
        file_size=1024 * 1024,
        duration_ms=500,
    )
    assert entry1.voice_profile_id == 1
    assert entry1.hit_count == 0

    # Conflict update
    updated1 = await upsert_tts_cache_entry(
        db_conn,
        cache_key="k1",
        text="hello",
        clean_text="hello",
        voice_profile_id=1,
        params_hash="h1",
        file_path="/tmp/k1_new.wav",
        file_size=2 * 1024 * 1024,
        duration_ms=750,
    )
    assert updated1.file_path == "/tmp/k1_new.wav"
    assert updated1.duration_ms == 750

    await upsert_tts_cache_entry(
        db_conn,
        cache_key="k2",
        text="world",
        clean_text="world",
        voice_profile_id=1,
        params_hash="h2",
        file_path="/tmp/k2.wav",
        file_size=512,
    )

    # Batch touch ignores empty and non-positive counts
    await batch_touch_tts_cache_entries(db_conn, {})
    await batch_touch_tts_cache_entries(db_conn, {"k1": 0, "k2": -3})
    await batch_touch_tts_cache_entries(db_conn, {"k1": 3, "k2": 1})

    fetched = await get_tts_cache_entry(db_conn, "k1")
    assert fetched is not None and fetched.hit_count == 3

    oldest = await get_oldest_tts_cache_entries(db_conn, limit=1)
    assert len(oldest) == 1

    stats = await get_tts_cache_stats(db_conn)
    assert stats["total_files"] == 2
    assert stats["total_hits"] == 4
    assert stats["total_size_bytes"] == 2 * 1024 * 1024 + 512

    assert await delete_tts_cache_entry(db_conn, "k1") is True
    assert await clear_all_tts_cache_entries(db_conn) == 1
    assert (await get_tts_cache_stats(db_conn))["total_files"] == 0


@pytest.mark.asyncio
async def test_insert_token_metric(db_conn: aiosqlite.Connection) -> None:
    row_id = await insert_token_metric(
        db_conn,
        session_id="sess-1",
        channel="chat",
        provider_id="deepseek",
        model_name="deepseek-chat",
        prompt_tokens=100,
        completion_tokens=50,
        estimated_cost=0.002,
        ttft_ms=120.5,
        tts_first_chunk_ms=250.0,
        total_latency_ms=800.0,
        tts_cached_chunks=1,
        tts_generated_chunks=2,
    )
    assert row_id >= 1
    cursor = await db_conn.execute(
        "SELECT total_tokens, tts_cached_chunks, tts_generated_chunks FROM token_usage_metrics WHERE id = ?;",
        (row_id,),
    )
    row = await cursor.fetchone()
    assert tuple(row) == (150, 1, 2)
