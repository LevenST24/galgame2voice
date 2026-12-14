"""
SQLite Schema Migrations and Version Management for galgame2voice.
Decouples DDL table definitions, indexing, seed initialization, and version upgrades
from runtime CRUD operations.
"""

import logging
import asyncio
import os
import sqlite3
import uuid
from pathlib import Path
from typing import NamedTuple
import aiosqlite

from galgame2voice.database.session import (
    get_schema_version,
    set_schema_version,
)
from galgame2voice.security.crypto import (
    MasterKeyError,
    decrypt_secret,
    encrypt_secret,
    is_encrypted_secret,
    upgrade_secret_encryption,
)
from galgame2voice.adapters.registry import PROVIDER_PRESETS, RETIRED_CHAT_MODELS

logger = logging.getLogger("galgame2voice.database.migrations")

# ==================== Schema Versioning & Migrations ====================

CURRENT_SCHEMA_VERSION = 7

# Version 7 was already used by local installations before the upstream sync.
# Keep its schema and migration semantics; never lower an installed user_version.
_USER_MEMORIES_TABLE_BODY = """(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL DEFAULT 'default_user',
    character_id INTEGER DEFAULT 1,
    category TEXT NOT NULL DEFAULT 'preference',
    fact_key TEXT NOT NULL,
    fact_value TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    recall_count INTEGER NOT NULL DEFAULT 0,
    last_recalled_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    fulfilled_at TEXT DEFAULT NULL
)"""

_CHARACTER_AFFECTION_TABLE_BODY = """(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL DEFAULT 'default_user',
    character_id INTEGER NOT NULL DEFAULT 1,
    affection_score INTEGER NOT NULL DEFAULT 0,
    affection_level INTEGER NOT NULL DEFAULT 1,
    current_emotion TEXT NOT NULL DEFAULT 'normal',
    interaction_count INTEGER NOT NULL DEFAULT 0,
    daily_points_earned INTEGER NOT NULL DEFAULT 0,
    last_interaction_date TEXT NOT NULL DEFAULT '',
    unlocked_dialogues TEXT NOT NULL DEFAULT '[]',
    custom_nickname TEXT DEFAULT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, character_id)
)"""


class _LegacyCascadeRebuild(NamedTuple):
    table: str
    columns: tuple[str, ...]
    table_body: str
    optional_columns: tuple[str, ...] = ()


_LEGACY_CASCADE_REBUILDS = (
    _LegacyCascadeRebuild("user_memories", (
        "id", "user_id", "character_id", "category", "fact_key", "fact_value",
        "confidence", "source_message_id", "recall_count", "last_recalled_at",
        "created_at", "updated_at",
    ), _USER_MEMORIES_TABLE_BODY, optional_columns=("fulfilled_at",)),
    _LegacyCascadeRebuild("character_affection", (
        "id", "user_id", "character_id", "affection_score", "affection_level",
        "current_emotion", "interaction_count", "daily_points_earned",
        "last_interaction_date", "unlocked_dialogues", "custom_nickname",
        "created_at", "updated_at",
    ), _CHARACTER_AFFECTION_TABLE_BODY),
)


async def _get_table_columns(conn: aiosqlite.Connection, table_name: str) -> set[str]:
    """Returns set of column names for an existing SQLite table."""
    try:
        cursor = await conn.execute(f"PRAGMA table_info({table_name});")
        rows = await cursor.fetchall()
        return {r["name"] for r in rows}
    except Exception:
        return set()


async def _add_column_if_missing(
    conn: aiosqlite.Connection,
    table_name: str,
    column_name: str,
    column_type: str,
    *,
    existing_columns: set[str] | None = None,
) -> bool:
    """Idempotently adds a column to a table if it does not already exist."""
    existing = existing_columns if existing_columns is not None else await _get_table_columns(conn, table_name)
    if column_name not in existing:
        await conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type};")
        existing.add(column_name)
        return True
    return False


async def _ensure_table_columns(
    conn: aiosqlite.Connection,
    table_name: str,
    columns: list[tuple[str, str]] | tuple[tuple[str, str], ...],
    *,
    column_cache: dict[str, set[str]] | None = None,
) -> None:
    """Idempotently ensures multiple columns exist on a table with a single PRAGMA table_info."""
    if column_cache is not None:
        existing = column_cache.get(table_name)
        if existing is None:
            existing = await _get_table_columns(conn, table_name)
            column_cache[table_name] = existing
    else:
        existing = await _get_table_columns(conn, table_name)
    for col_name, col_type in columns:
        await _add_column_if_missing(
            conn, table_name, col_name, col_type, existing_columns=existing
        )


def _read_console_token_file() -> str:
    """The token the user copies from data/.console_token, or "" when there is none."""
    try:
        from galgame2voice.config import get_settings
        return (get_settings().data_dir / ".console_token").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _save_console_token_file(token: str) -> None:
    """Securely writes console token to data/.console_token (0600 permissions)."""
    try:
        from galgame2voice.config import get_settings
        token_file = get_settings().data_dir / ".console_token"
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(token.strip(), encoding="utf-8")
        try:
            os.chmod(token_file, 0o600)
        except OSError:
            pass
        masked = token[:4] + "****" + token[-4:]
        logger.warning(
            "Saved console access token to data/.console_token (masked: %s). "
            "Override anytime via GALGAME2VOICE_CONSOLE_TOKEN env var.",
            masked,
        )
    except Exception as exc:
        logger.warning("Could not write console token to file: %s", exc)


def _initial_audio_retention_minutes() -> int:
    """First value of the web retention setting: GALGAME2VOICE_AUDIO_RETENTION_MINUTES, else 30.

    The cleanup worker reads the stored setting, so the variable only takes effect here.
    Values outside the web page's 1 to 10080 range fall back to 30.
    """
    try:
        from galgame2voice.config import get_settings
        minutes = int(get_settings().audio_retention_minutes)
    except Exception:
        return 30
    return minutes if 1 <= minutes <= 10080 else 30


async def _migration_v1_base_schema(conn: aiosqlite.Connection) -> None:
    """Migration 1: Base table creation, primary indexes, and initial seeds."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            active_provider_id TEXT NOT NULL DEFAULT 'deepseek',
            active_voice_profile_id INTEGER DEFAULT NULL,
            gpt_sovits_url TEXT NOT NULL DEFAULT 'http://127.0.0.1:9880',
            audio_output_dir TEXT NOT NULL DEFAULT 'audio',
            audio_retention_minutes INTEGER NOT NULL DEFAULT 30,
            audio_cleanup_interval_sec INTEGER NOT NULL DEFAULT 600,
            speed_factor REAL NOT NULL DEFAULT 1.0,
            temperature REAL NOT NULL DEFAULT 1.0,
            top_k INTEGER NOT NULL DEFAULT 15,
            top_p REAL NOT NULL DEFAULT 1.0,
            seed INTEGER NOT NULL DEFAULT -1,
            batch_size INTEGER NOT NULL DEFAULT 1,
            text_split_method TEXT NOT NULL DEFAULT 'cut1',
            fragment_interval REAL NOT NULL DEFAULT 0.3,
            telegram_bot_token TEXT NOT NULL DEFAULT '',
            telegram_bot_username TEXT NOT NULL DEFAULT 'galgame2voice_bot',
            telegram_proxy_host TEXT NOT NULL DEFAULT '127.0.0.1',
            telegram_proxy_port INTEGER NOT NULL DEFAULT 10809,
            telegram_proxy_enabled INTEGER NOT NULL DEFAULT 0,
            telegram_enabled INTEGER NOT NULL DEFAULT 0,
            console_token TEXT NOT NULL DEFAULT '',
            console_url TEXT NOT NULL DEFAULT '',
            max_history_messages INTEGER NOT NULL DEFAULT 10,
            inference_precision TEXT NOT NULL DEFAULT 'auto',
            stt_engine TEXT NOT NULL DEFAULT 'browser',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS providers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            api_base_url TEXT NOT NULL,
            api_key TEXT NOT NULL DEFAULT '',
            chat_model TEXT NOT NULL,
            stt_model TEXT NOT NULL DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 0,
            custom_headers TEXT NOT NULL DEFAULT '{}',
            reasoning_effort TEXT DEFAULT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_providers_is_active ON providers(is_active);")

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS voice_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            gpt_weights_path TEXT NOT NULL,
            sovits_weights_path TEXT NOT NULL,
            ref_audio_path TEXT NOT NULL,
            prompt_text TEXT NOT NULL,
            prompt_lang TEXT NOT NULL DEFAULT 'ja',
            text_lang TEXT NOT NULL DEFAULT 'ja',
            system_prompt TEXT NOT NULL DEFAULT '',
            is_default INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_voice_profiles_is_default ON voice_profiles(is_default);")

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            channel TEXT NOT NULL DEFAULT 'web',
            user_id TEXT NOT NULL DEFAULT '',
            voice_profile_id INTEGER REFERENCES voice_profiles(id) ON DELETE SET NULL,
            custom_system_prompt TEXT DEFAULT NULL,
            title TEXT NOT NULL DEFAULT '',
            settings_json TEXT DEFAULT NULL,
            token_budget INTEGER NOT NULL DEFAULT 4096,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_channel ON sessions(channel);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_voice_profile ON sessions(voice_profile_id);")

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            role TEXT NOT NULL,
            content_chinese TEXT NOT NULL,
            content_japanese TEXT NOT NULL DEFAULT '',
            audio_url TEXT NOT NULL DEFAULT '',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_id ON messages(session_id);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_created ON messages(session_id, created_at);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_role_session ON messages(session_id, role);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_id_desc ON messages(session_id, id DESC);")

    await conn.execute(f"CREATE TABLE IF NOT EXISTS user_memories {_USER_MEMORIES_TABLE_BODY};")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_user_memories_user_cat ON user_memories(user_id, category);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_user_memories_char_key ON user_memories(character_id, fact_key);")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_memories_user_char_updated "
        "ON user_memories(user_id, character_id, updated_at DESC);"
    )

    await conn.execute(f"CREATE TABLE IF NOT EXISTS character_affection {_CHARACTER_AFFECTION_TABLE_BODY};")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_affection_user_char ON character_affection(user_id, character_id);")

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS tts_cache_entries (
            cache_key TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            clean_text TEXT NOT NULL,
            voice_profile_id INTEGER DEFAULT 1,
            params_hash TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            duration_ms INTEGER DEFAULT 0,
            hit_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_accessed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_tts_cache_last_accessed ON tts_cache_entries(last_accessed_at);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_tts_cache_clean_text ON tts_cache_entries(clean_text);")

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS token_usage_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            session_id TEXT NOT NULL DEFAULT 'default',
            channel TEXT NOT NULL DEFAULT 'web',
            provider_id TEXT NOT NULL,
            model_name TEXT NOT NULL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            estimated_cost REAL NOT NULL DEFAULT 0.0,
            ttft_ms REAL NOT NULL DEFAULT 0.0,
            tts_first_chunk_ms REAL NOT NULL DEFAULT 0.0,
            total_latency_ms REAL NOT NULL DEFAULT 0.0,
            tts_cached_chunks INTEGER NOT NULL DEFAULT 0,
            tts_generated_chunks INTEGER NOT NULL DEFAULT 0
        );
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_metrics_timestamp ON token_usage_metrics(timestamp);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_metrics_provider ON token_usage_metrics(provider_id);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_metrics_session ON token_usage_metrics(session_id);")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_token_usage_provider_tokens ON token_usage_metrics(provider_id, total_tokens);")

    # New installations start without a voice; users import/create one.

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


async def _migration_v2_columns(
    conn: aiosqlite.Connection, column_cache: dict[str, set[str]] | None = None
) -> None:
    """Migration 2: Ensure providers and voice_profiles tables have all required columns."""
    await _ensure_table_columns(
        conn,
        "providers",
        [
            ("name", "TEXT NOT NULL DEFAULT ''"),
            ("api_base_url", "TEXT NOT NULL DEFAULT ''"),
            ("chat_model", "TEXT NOT NULL DEFAULT ''"),
            ("stt_model", "TEXT NOT NULL DEFAULT ''"),
            ("custom_headers", "TEXT NOT NULL DEFAULT '{}'"),
        ],
        column_cache=column_cache,
    )

    await _ensure_table_columns(
        conn,
        "voice_profiles",
        [
            ("description", "TEXT NOT NULL DEFAULT ''"),
            ("system_prompt", "TEXT NOT NULL DEFAULT ''"),
            ("prompt_lang", "TEXT NOT NULL DEFAULT 'ja'"),
            ("text_lang", "TEXT NOT NULL DEFAULT 'ja'"),
            ("ref_audio_path", "TEXT NOT NULL DEFAULT ''"),
            ("prompt_text", "TEXT NOT NULL DEFAULT ''"),
        ],
        column_cache=column_cache,
    )


async def _migration_v3_security_and_indexes(
    conn: aiosqlite.Connection, column_cache: dict[str, set[str]] | None = None
) -> None:
    """Migration 3: Settings security columns, memory uniqueness, and composite query indexes."""
    await _ensure_table_columns(
        conn,
        "settings",
        [
            ("telegram_admin_ids", "TEXT NOT NULL DEFAULT ''"),
            ("allow_private_llm_endpoints", "INTEGER NOT NULL DEFAULT 0"),
            ("inference_precision", "TEXT NOT NULL DEFAULT 'auto'"),
            ("telegram_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("stt_engine", "TEXT NOT NULL DEFAULT 'browser'"),
        ],
        column_cache=column_cache,
    )

    # user_memories uniqueness cleanup and index
    try:
        await conn.execute("UPDATE user_memories SET character_id = 1 WHERE character_id IS NULL;")
        await conn.execute("""
            DELETE FROM user_memories
            WHERE id NOT IN (
                SELECT MAX(id) FROM user_memories
                GROUP BY user_id, character_id, fact_key
            );
        """)
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_user_memories_key ON user_memories(user_id, character_id, fact_key);"
        )
    except Exception as exc:
        logger.debug("user_memories index migration skipped or already satisfied: %s", exc)

    # Composite query indexes
    try:
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_created ON messages(session_id, created_at);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_id_desc ON messages(session_id, id DESC);")
    except Exception as exc:
        logger.debug("Composite index creation skipped: %s", exc)


async def _migration_v4_prompts_and_self_healing(conn: aiosqlite.Connection) -> None:
    """Migration 4: Upgrade legacy default voice profile prompt with dynamic TTS parameters and ensure TTS cache indexes."""
    try:
        cur = await conn.execute("SELECT id, system_prompt FROM voice_profiles WHERE is_default = 1 OR id = 1;")
        rows = await cur.fetchall()
        for row in rows:
            if not row or not row["system_prompt"]:
                continue
            curr_prompt = row["system_prompt"]
            if '"tts":' not in curr_prompt and '{"chinese":' in curr_prompt:
                new_prompt = curr_prompt.replace(
                    '{"chinese": "显示给玩家的中文台词", "japanese": "对应的口语化日文台词"}',
                    '{"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, "chinese": "显示给玩家的中文台词", "japanese": "对应的口语化日文台词"}'
                )
                if "动态决定语音推理参数" not in new_prompt:
                    new_prompt = new_prompt.replace(
                        "你必须严格输出如下 JSON 格式",
                        "你必须严格输出如下 JSON 格式，在最开头根据语境动态决定语音推理参数（speed 语速: 0.5~1.5 请大胆调节！激动时可设为1.3以上，低落时设为0.7以下, temp 温度: 0.60~1.20, emotion 情绪: gentle|shy|happy|tsundere|cool|sad|angry）"
                    )
                await conn.execute("UPDATE voice_profiles SET system_prompt = ? WHERE id = ?;", (new_prompt, row["id"]))
            elif '请大胆调节！' not in curr_prompt and '动态决定语音推理参数' in curr_prompt:
                new_prompt = curr_prompt.replace(
                    "speed 语速: 0.70~1.35",
                    "speed 语速: 0.5~1.5 请大胆调节！激动时可设为1.3以上，低落时设为0.7以下"
                )
                await conn.execute("UPDATE voice_profiles SET system_prompt = ? WHERE id = ?;", (new_prompt, row["id"]))
    except Exception as exc:
        logger.debug("Could not auto-upgrade default voice profile system prompt: %s", exc)

    # Ensure cache indexes
    try:
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_tts_cache_last_accessed ON tts_cache_entries(last_accessed_at);")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_tts_cache_clean_text ON tts_cache_entries(clean_text);")
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        pass


async def _migration_v5_precision_and_column_integrity(
    conn: aiosqlite.Connection, column_cache: dict[str, set[str]] | None = None
) -> None:
    """Migration 5: Ensure settings table has inference_precision and all security/runtime columns."""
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


async def _migration_v6_session_titles_and_settings(
    conn: aiosqlite.Connection, column_cache: dict[str, set[str]] | None = None
) -> None:
    """Migration 6: Ensure sessions table has title and settings_json columns."""
    await _ensure_table_columns(
        conn,
        "sessions",
        [
            ("title", "TEXT NOT NULL DEFAULT ''"),
            ("settings_json", "TEXT DEFAULT NULL"),
        ],
        column_cache=column_cache,
    )
    try:
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_id_desc ON messages(session_id, id DESC);")
    except Exception as exc:
        logger.debug("idx_messages_session_id_desc index creation skipped: %s", exc)


async def _migration_v7_legacy_character_fk_rebuild(conn: aiosqlite.Connection) -> None:
    """Retain memories and affection when a voice profile is deleted.

    Version 7 previously allowed a failed rebuild to be deferred. Inspect the FK
    even on v7 databases, but only rebuild tables that still carry the legacy FK.
    Both tables change in one transaction; errors roll back rather than silently
    marking an incomplete migration as applied.
    """
    pending = []
    for spec in _LEGACY_CASCADE_REBUILDS:
        fks = await (await conn.execute(f"PRAGMA foreign_key_list({spec.table})")).fetchall()
        if not any(row[2] == "voice_profiles" and row[3] == "character_id"
                   and str(row[6]).upper() == "CASCADE" for row in fks):
            continue
        columns = {row[1] for row in await (await conn.execute(f"PRAGMA table_info({spec.table})")).fetchall()}
        required_columns = set(spec.columns)
        allowed_columns = required_columns | set(spec.optional_columns)
        if not required_columns.issubset(columns) or not columns.issubset(allowed_columns):
            raise RuntimeError(f"数据库表 {spec.table} 的结构无法安全迁移，原数据已保留，请使用匹配的程序版本。")
        copy_columns = tuple(c for c in (*spec.columns, *spec.optional_columns) if c in columns)
        definitions = await (await conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') "
            "AND sql IS NOT NULL ORDER BY type,name", (spec.table,),
        )).fetchall()
        counter_row = await (await conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (spec.table,))).fetchone()
        pending.append((spec, copy_columns, [row[0] for row in definitions], int(counter_row[0]) if counter_row else 0))
    if not pending:
        return

    # SQLite ignores foreign_keys changes inside an open transaction.
    await conn.commit()
    fk_row = await (await conn.execute("PRAGMA foreign_keys")).fetchone()
    foreign_keys = int(fk_row[0]) if fk_row is not None else 0
    await conn.execute("PRAGMA foreign_keys=OFF")
    try:
        await conn.execute("BEGIN IMMEDIATE")
        for spec, copy_columns, definitions, counter in pending:
            temporary = f"{spec.table}__fk_rebuild"
            columns_sql = ", ".join(copy_columns)
            await conn.execute(f"CREATE TABLE {temporary} {spec.table_body}")
            await conn.execute(f"INSERT INTO {temporary} ({columns_sql}) SELECT {columns_sql} FROM {spec.table}")
            await conn.execute(f"DROP TABLE {spec.table}")
            await conn.execute(f"ALTER TABLE {temporary} RENAME TO {spec.table}")
            for definition in definitions:
                await conn.execute(definition)
            await conn.execute(
                "UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name=?", (counter, spec.table),
            )
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    finally:
        await conn.execute(f"PRAGMA foreign_keys={int(foreign_keys)}")
    logger.info("Rebuilt legacy character foreign keys in %s; existing records retained",
                ", ".join(spec.table for spec, _, _, _ in pending))


async def run_schema_migrations(
    conn: aiosqlite.Connection,
    *,
    _column_cache: dict[str, set[str]] | None = None,
) -> int:
    """
    Executes SQLite schema migrations idempotently using PRAGMA user_version.
    Guarantees that databases upgrade safely without losing any user data.
    """
    current_version = await get_schema_version(conn)
    if current_version > CURRENT_SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库来自较新的版本（数据库版本 {current_version}，当前程序最高支持 {CURRENT_SCHEMA_VERSION}），"
            "请使用对应的新版本程序，原数据已保留。"
        )

    column_cache = _column_cache if _column_cache is not None else {}

    if current_version < 1:
        await _migration_v1_base_schema(conn)
        current_version = 1
        await set_schema_version(conn, 1)

    if current_version < 2:
        await _migration_v2_columns(conn, column_cache=column_cache)
        current_version = 2
        await set_schema_version(conn, 2)

    if current_version < 3:
        await _migration_v3_security_and_indexes(conn, column_cache=column_cache)
        current_version = 3
        await set_schema_version(conn, 3)

    if current_version < 4:
        await _migration_v4_prompts_and_self_healing(conn)
        current_version = 4
        await set_schema_version(conn, 4)

    if current_version < 5:
        await _migration_v5_precision_and_column_integrity(conn, column_cache=column_cache)
        current_version = 5
        await set_schema_version(conn, 5)

    if current_version < 6:
        await _migration_v6_session_titles_and_settings(conn, column_cache=column_cache)
        current_version = 6
        await set_schema_version(conn, 6)

    await _migration_v7_legacy_character_fk_rebuild(conn)
    if current_version < 7:
        current_version = 7
        await set_schema_version(conn, 7)

    # Additive reply metadata: keep user_version compatible with older builds.
    await _ensure_table_columns(
        conn,
        "messages",
        [
            ("lines_json", "TEXT DEFAULT NULL"),
            ("reply_to_message_id", "INTEGER DEFAULT NULL"),
        ],
        column_cache=column_cache,
    )
    await _ensure_table_columns(
        conn,
        "providers",
        [("reasoning_effort", "TEXT DEFAULT NULL")],
        column_cache=column_cache,
    )
    await _ensure_table_columns(
        conn,
        "voice_profiles",
        [("package_id", "TEXT DEFAULT NULL")],
        column_cache=column_cache,
    )
    await _ensure_table_columns(
        conn,
        "user_memories",
        [("fulfilled_at", "TEXT DEFAULT NULL")],
        column_cache=column_cache,
    )
    # Up to 3.2.11 a Chinese or English reference clip also set the lines' language;
    # the voiced lines are always Japanese.
    await conn.execute(
        "UPDATE voice_profiles SET text_lang = 'ja' WHERE text_lang <> 'ja' AND text_lang = prompt_lang;"
    )
    # Chats deleted on one device, so another device drops its copy instead of restarting it empty.
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS deleted_sessions (id TEXT PRIMARY KEY, deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
    )
    try:
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_reply_to ON messages(session_id, reply_to_message_id);")
    except Exception as exc:
        logger.debug("idx_messages_session_reply_to index creation skipped: %s", exc)
    try:
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_memories_user_char_updated "
            "ON user_memories(user_id, character_id, updated_at DESC);"
        )
    except Exception as exc:
        logger.debug("idx_user_memories_user_char_updated index creation skipped: %s", exc)
    return current_version


async def init_schema_and_seeds(conn: aiosqlite.Connection) -> None:
    """Create tables, indexes, apply schema version migrations, and guarantee credentials."""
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


_VOICE_PROFILE_PATH_COLUMNS = ("ref_audio_path", "gpt_weights_path", "sovits_weights_path")


def _portable_voice_path(raw: str, root: Path) -> str | None:
    """Root-relative path of an absolute path into this install or a copied old one,
    or the same file in the engine folder after it moved."""
    path = Path(raw)
    if not path.is_absolute():
        return _moved_engine_voice_path(raw, root)
    # data/ and characters/ copied from an old install keep their tails.
    candidates = [path] + [
        root.joinpath(*path.parts[i:])
        for i, part in enumerate(path.parts)
        if part in ("characters", "data", "audio")
    ]
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            if resolved.is_file() and resolved.is_relative_to(root):
                return resolved.relative_to(root).as_posix()
        except OSError:
            continue
    return _moved_engine_voice_path(raw, root)


def _moved_engine_voice_path(raw: str, root: Path) -> str | None:
    """A missing path into an engine folder that moved, re-pointed at the current one."""
    from galgame2voice.utils.path_guard import find_moved_engine_file

    path = Path(raw)
    try:
        if not raw or (path if path.is_absolute() else root / path).is_file():
            return None
        moved = find_moved_engine_file(raw)
        if moved is None:
            return None
        moved = moved.resolve()
        return moved.relative_to(root).as_posix() if moved.is_relative_to(root) else str(moved)
    except OSError:
        return None


async def auto_heal_voice_profiles(conn: aiosqlite.Connection) -> int:
    """
    Make existing in-project voice files portable without changing identity.

    External audio, files outside this install and missing files keep their
    value (a missing engine-folder file follows the engine folder if it moved);
    missing package files are repaired by CharacterManager.sync_with_db
    only after a unique package/profile match.
    """
    from galgame2voice.config import get_settings

    project_root = get_settings().project_root
    columns = ", ".join(_VOICE_PROFILE_PATH_COLUMNS)
    cursor = await conn.execute(f"SELECT id, {columns} FROM voice_profiles;")
    rows = await cursor.fetchall()

    def canonical_paths() -> list[tuple[str, str, int]]:
        root = project_root.resolve()
        return [
            (column, relative, row["id"])
            for row in rows
            for column in _VOICE_PROFILE_PATH_COLUMNS
            if (relative := _portable_voice_path(str(row[column] or ""), root)) is not None
        ]

    changes = await asyncio.to_thread(canonical_paths)
    for column, relative, profile_id in changes:
        await conn.execute(
            f"UPDATE voice_profiles SET {column} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?;",
            (relative, profile_id),
        )
    return len(changes)
