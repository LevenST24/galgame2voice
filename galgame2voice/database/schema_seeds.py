"""
Default seed data and post-migration initialization for galgame2voice.
"""

import logging
import uuid
import aiosqlite

from galgame2voice.adapters.registry import PROVIDER_PRESETS, RETIRED_CHAT_MODELS
from galgame2voice.database.migration_helpers import (
    _ensure_table_columns,
    _initial_audio_retention_minutes,
    _read_console_token_file,
    _save_console_token_file,
    auto_heal_voice_profiles,
)
from galgame2voice.security.crypto import (
    MasterKeyError,
    decrypt_secret,
    encrypt_secret,
    is_encrypted_secret,
    upgrade_secret_encryption,
)

logger = logging.getLogger("galgame2voice.database.migrations")


async def _seed_v1_defaults(conn: aiosqlite.Connection) -> None:
    """Seed default providers and settings rows on initial v1 schema creation."""
    # Seed Providers
    cursor = await conn.execute("SELECT COUNT(*) FROM providers;")
    count_row = await cursor.fetchone()
    count = count_row[0] if count_row else 0
    if count == 0:
        for p_id, preset in PROVIDER_PRESETS.items():
            is_active = 1 if p_id == "deepseek" else 0
            await conn.execute(
                """
                INSERT OR IGNORE INTO providers (
                    id, name, api_base_url, api_key, chat_model, stt_model, is_active, custom_headers, reasoning_effort
                ) VALUES (?, ?, ?, '', ?, ?, ?, '{}', ?);
                """,
                (
                    preset["id"],
                    preset["name"],
                    preset.get("default_base_url", ""),
                    preset.get("default_chat_model", ""),
                    preset.get("default_stt_model", ""),
                    is_active,
                    preset.get("default_reasoning_effort"),
                ),
            )

    # Seed Settings
    cursor = await conn.execute("SELECT COUNT(*) FROM settings WHERE id = 1;")
    count_row = await cursor.fetchone()
    count = count_row[0] if count_row else 0
    if count == 0:
        token = uuid.uuid4().hex
        _save_console_token_file(token)
        encrypted_token = encrypt_secret(token)
        await conn.execute("""
            INSERT OR IGNORE INTO settings (
                id, active_provider_id, active_voice_profile_id, gpt_sovits_url,
                audio_output_dir, audio_retention_minutes, audio_cleanup_interval_sec,
                speed_factor, temperature, top_k, top_p, seed, batch_size,
                text_split_method, fragment_interval, telegram_bot_token,
                telegram_bot_username, telegram_proxy_host, telegram_proxy_port,
                telegram_proxy_enabled, telegram_enabled, console_token, console_url, max_history_messages
            ) VALUES (
                1, 'deepseek', NULL, 'http://127.0.0.1:9880',
                'audio', ?, 600,
                1.0, 1.0, 15, 1.0, -1, 1,
                'cut1', 0.3, '',
                'galgame2voice_bot', '127.0.0.1', 10809,
                0, 0, ?, '', 10
            );
        """, (_initial_audio_retention_minutes(), encrypted_token))


async def init_schema_and_seeds(conn: aiosqlite.Connection) -> None:
    """Create tables, indexes, apply schema version migrations, and guarantee credentials."""
    from galgame2voice.database.migrations import run_schema_migrations

    conn.row_factory = aiosqlite.Row
    column_cache: dict[str, set[str]] = {}
    await run_schema_migrations(conn, _column_cache=column_cache)

    # Always ensure settings columns exist even on existing databases with legacy schema history
    await _ensure_table_columns(
        conn,
        "settings",
        [
            ("inference_precision", "TEXT NOT NULL DEFAULT 'auto'"),
            ("telegram_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("telegram_admin_ids", "TEXT NOT NULL DEFAULT ''"),
            ("allow_private_llm_endpoints", "INTEGER NOT NULL DEFAULT 0"),
            ("stt_engine", "TEXT NOT NULL DEFAULT 'browser'"),
        ],
        column_cache=column_cache,
    )

    # Always ensure sessions columns exist even on legacy databases
    await _ensure_table_columns(
        conn,
        "sessions",
        [
            ("title", "TEXT NOT NULL DEFAULT ''"),
            ("settings_json", "TEXT DEFAULT NULL"),
        ],
        column_cache=column_cache,
    )

    # Composite query index for recent message history retrieval
    await _ensure_table_columns(
        conn,
        "messages",
        [("reply_to_message_id", "INTEGER DEFAULT NULL")],
        column_cache=column_cache,
    )
    try:
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_id_desc ON messages(session_id, id DESC);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_reply_to ON messages(session_id, reply_to_message_id);")
    except Exception as exc:
        logger.debug("composite messages index creation skipped: %s", exc)

    # 4. Transparent migration: encrypt existing plaintext credentials at rest
    try:
        cursor = await conn.execute("SELECT id, api_key FROM providers WHERE api_key IS NOT NULL AND api_key != '';")
        p_rows = await cursor.fetchall()
        for p_row in p_rows:
            p_id, p_key = p_row["id"], p_row["api_key"]
            if p_key:
                upgraded = upgrade_secret_encryption(p_key)
                if upgraded != p_key:
                    await conn.execute("UPDATE providers SET api_key = ? WHERE id = ?;", (upgraded, p_id))

        cursor = await conn.execute("SELECT telegram_bot_token, console_token FROM settings WHERE id = 1;")
        s_row = await cursor.fetchone()
        if s_row:
            tg_token = s_row["telegram_bot_token"]
            c_token = s_row["console_token"]
            if tg_token:
                upgraded = upgrade_secret_encryption(tg_token)
                if upgraded != tg_token:
                    await conn.execute("UPDATE settings SET telegram_bot_token = ? WHERE id = 1;", (upgraded,))
            if c_token:
                upgraded = upgrade_secret_encryption(c_token)
                if upgraded != c_token:
                    await conn.execute("UPDATE settings SET console_token = ? WHERE id = 1;", (upgraded,))
    except Exception:
        logger.error("Credentials encryption migration failed; startup aborted", exc_info=True)
        raise

    # Guarantee a console token exists so the API is never left unauthenticated.
    # The token is saved encrypted in the DB, and written to data/.console_token (0600).
    # Logs NEVER print the complete plaintext token (only masked).
    try:
        cursor = await conn.execute("SELECT console_token FROM settings WHERE id = 1;")
        row = await cursor.fetchone()
        stored_token = str(row["console_token"] or "").strip() if row is not None else ""
        token_to_store = ""
        if row is not None and not stored_token:
            token_to_store = uuid.uuid4().hex
            _save_console_token_file(token_to_store)
        elif is_encrypted_secret(stored_token) and not decrypt_secret(stored_token):
            # Windows saves the token for the account that wrote it. After the data folder
            # moves to another computer or Windows user it reads back empty, and the token
            # in data/.console_token never matches again. Store the file's token for this
            # account, or a new one when the file is gone.
            token_to_store = _read_console_token_file()
            if not token_to_store:
                token_to_store = uuid.uuid4().hex
                _save_console_token_file(token_to_store)
            logger.warning(
                "保存的访问令牌是在另一台电脑或另一个 Windows 用户下加密的，这里读不出来，"
                "已改用 data/.console_token 里的令牌。"
            )
        if token_to_store:
            await conn.execute(
                "UPDATE settings SET console_token = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1;",
                (encrypt_secret(token_to_store),),
            )
    except MasterKeyError:
        raise
    except Exception as exc:
        logger.debug("Could not auto-generate missing console token in init_schema_and_seeds: %s", exc)

    # Ensure all built-in provider presets exist in the providers table (e.g. siliconflow, moonshot for older DBs)
    try:
        for preset in PROVIDER_PRESETS.values():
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

    except Exception as exc:
        logger.debug("Provider presets sync during schema init skipped: %s", exc)

    from galgame2voice.database.crud_modules.providers import same_url_origin  # crud_modules imports this module

    cursor = await conn.execute("SELECT id, chat_model, api_base_url FROM providers;")
    for p_id, old_model, base_url in await cursor.fetchall():
        target = RETIRED_CHAT_MODELS.get((p_id, old_model))
        # Only the official endpoint retired the old name; a relay may still serve it.
        official = PROVIDER_PRESETS[p_id]["default_base_url"] if target else ""
        if not target or ((base_url or "").strip() and not same_url_origin(base_url, official)):
            continue
        new_model, effort = target
        await conn.execute(
            "UPDATE providers SET chat_model = ?, reasoning_effort = COALESCE(?, reasoning_effort), "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND chat_model = ?;",
            (new_model, effort, p_id, old_model),
        )

    # Auto-heal missing or broken reference audio paths across existing voice profiles
    try:
        await auto_heal_voice_profiles(conn)
    except Exception as exc:
        logger.debug("Auto-heal voice profiles during schema init skipped: %s", exc)

    await conn.commit()
