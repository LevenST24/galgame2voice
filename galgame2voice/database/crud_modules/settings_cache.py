"""
Settings, TTS Cache metadata, and telemetry metrics CRUD operations for SQLite in galgame2voice.
"""

import hmac
import logging
import sqlite3
from typing import Any

import aiosqlite

from galgame2voice.database.crud_modules.providers import is_masked_key, mask_api_key
from galgame2voice.database.crud_modules.tts_cache_crud import (
    batch_touch_tts_cache_entries,
    clear_all_tts_cache_entries,
    delete_tts_cache_entry,
    get_oldest_tts_cache_entries,
    get_tts_cache_entry,
    get_tts_cache_stats,
    insert_token_metric,
    summarize_token_metrics,
    upsert_tts_cache_entry,
)
from galgame2voice.database.migrations import init_schema_and_seeds
from galgame2voice.database.models import (
    SettingsInDB,
    SettingsResponse,
    SettingsUpdate,
)
from galgame2voice.database.session import immediate_transaction
from galgame2voice.security.crypto import decrypt_secret, encrypt_secret

logger = logging.getLogger("galgame2voice.database.crud_modules.settings_cache")

__all__ = [
    "get_settings",
    "get_settings_raw",
    "update_settings",
    "verify_console_token",
    "get_tts_cache_entry",
    "batch_touch_tts_cache_entries",
    "upsert_tts_cache_entry",
    "delete_tts_cache_entry",
    "get_oldest_tts_cache_entries",
    "get_tts_cache_stats",
    "clear_all_tts_cache_entries",
    "insert_token_metric",
    "summarize_token_metrics",
]


async def get_settings_raw(conn: aiosqlite.Connection) -> SettingsInDB:
    """Reads raw decrypted settings entity from database."""
    conn.row_factory = aiosqlite.Row
    try:
        cursor = await conn.execute("SELECT * FROM settings WHERE id = 1;")
        row = await cursor.fetchone()
        if not row:
            await init_schema_and_seeds(conn)
            cursor = await conn.execute("SELECT * FROM settings WHERE id = 1;")
            row = await cursor.fetchone()
        if row:
            data = dict(row)
            data["allow_private_llm_endpoints"] = bool(data.get("allow_private_llm_endpoints", 0))
            data["console_token"] = decrypt_secret(data.get("console_token", ""))
            return SettingsInDB(**data)
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        # Column-based settings table or columns missing; fall through to KV schema query
        pass

    # Fallback if settings table is key-value schema (e.g. in test fixture)
    try:
        cursor = await conn.execute("SELECT key, value FROM settings;")
        rows = await cursor.fetchall()
        kv = {r["key"]: r["value"] for r in rows}
        return SettingsInDB(
            id=1,
            active_provider_id=kv.get("active_provider_id", "deepseek"),
            active_voice_profile_id=int(kv.get("active_voice_profile_id", 1)) if kv.get("active_voice_profile_id") else 1,
            max_history_messages=int(kv.get("max_history_messages", 10)) if kv.get("max_history_messages") else 10,
            console_token=decrypt_secret(kv.get("console_token", "")),
        )
    except Exception:
        # Return default settings instance if both column-based and KV queries fail
        return SettingsInDB(id=1)


async def get_settings(conn: aiosqlite.Connection, mask: bool = True) -> SettingsResponse:
    """Reads settings from database with optional API key masking."""
    raw = await get_settings_raw(conn)
    resp_data = raw.model_dump()
    if mask:
        resp_data["console_token"] = mask_api_key(raw.console_token)
    return SettingsResponse(**resp_data)


async def update_settings(conn: aiosqlite.Connection, updates: SettingsUpdate) -> SettingsResponse:
    """Updates runtime settings with encryption for secrets."""
    # Ensure the settings row exists before updating: on a fresh DB this seeds
    # schema + row, otherwise the UPDATE below (WHERE id = 1) is a silent no-op.
    await get_settings_raw(conn)
    fields = []
    values: list[Any] = []

    update_dict = updates.model_dump(exclude_unset=True)
    allowed_columns = {
        "active_provider_id", "active_voice_profile_id", "gpt_sovits_url", "audio_output_dir",
        "audio_retention_minutes", "voice_keep_days", "audio_cleanup_interval_sec", "speed_factor", "temperature",
        "top_k", "top_p", "seed", "batch_size", "text_split_method", "fragment_interval",
        "allow_private_llm_endpoints", "console_url", "max_history_messages", "inference_precision",
        "stt_engine", "console_token",
    }
    if update_dict.keys() - allowed_columns:
        raise ValueError("Unsupported settings update columns")
    if "active_provider_id" in update_dict and update_dict["active_provider_id"]:
        from galgame2voice.adapters.registry import get_provider_preset

        raw_pid = str(update_dict["active_provider_id"]).strip()
        preset = get_provider_preset(raw_pid)
        update_dict["active_provider_id"] = preset["id"] if preset else raw_pid
    for k, v in update_dict.items():
        if k == "console_token":
            if v is not None and not is_masked_key(str(v)):
                cleaned = str(v).strip()
                fields.append(f"{k} = ?")
                values.append(encrypt_secret(cleaned) if cleaned else "")
        elif k == "allow_private_llm_endpoints":
            fields.append(f"{k} = ?")
            values.append(1 if v else 0)
        elif k == "stt_engine":
            fields.append("stt_engine = ?")
            values.append(str(v or "browser").strip())
        else:
            fields.append(f"{k} = ?")
            values.append(v)

    if fields or ("active_provider_id" in update_dict and update_dict["active_provider_id"]):
        async with immediate_transaction(conn):
            if fields:
                fields.append("updated_at = CURRENT_TIMESTAMP")
                query = f"UPDATE settings SET {', '.join(fields)} WHERE id = 1;"
                await conn.execute(query, tuple(values))

            if "active_provider_id" in update_dict and update_dict["active_provider_id"]:
                prov_id = str(update_dict["active_provider_id"]).strip()
                from galgame2voice.adapters.registry import get_provider_preset

                preset = get_provider_preset(prov_id)
                if preset:
                    prov_id = preset["id"]
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO providers (
                            id, name, api_base_url, api_key, chat_model, stt_model, is_active, custom_headers, reasoning_effort
                        ) VALUES (?, ?, ?, '', ?, ?, 0, '{}', ?);
                        """,
                        (
                            preset["id"],
                            preset["name"],
                            preset.get("default_base_url", ""),
                            preset.get("default_chat_model", ""),
                            preset.get("default_stt_model", ""),
                            preset.get("default_reasoning_effort"),
                        ),
                    )
                await conn.execute("UPDATE providers SET is_active = 0;")
                await conn.execute("UPDATE providers SET is_active = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?;", (prov_id,))
            if "active_voice_profile_id" in update_dict:
                from galgame2voice.database.crud_modules.voice_profiles import invalidate_profiles_after_commit

                await invalidate_profiles_after_commit(conn)

    return await get_settings(conn, mask=True)


async def verify_console_token(conn: aiosqlite.Connection, token: str) -> bool:
    """Verifies if the provided token matches the configured console token."""
    if not token:
        return False
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT console_token FROM settings WHERE id = 1;")
    row = await cursor.fetchone()
    if not row:
        return False
    stored = str(row["console_token"] or "")
    if not stored:
        return False
    decrypted = decrypt_secret(stored)
    # Compare bytes: compare_digest raises TypeError on non-ASCII str, which became a 500.
    return hmac.compare_digest(decrypted.encode("utf-8"), token.encode("utf-8"))
