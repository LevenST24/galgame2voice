"""
SQLite Schema Migrations and Version Management for galgame2voice.
Decouples DDL table definitions, indexing, seed initialization, and version upgrades
from runtime CRUD operations.
"""

import logging
import sqlite3
import aiosqlite

from galgame2voice.database.migration_helpers import (
    _CHARACTER_AFFECTION_TABLE_BODY,
    _LEGACY_CASCADE_REBUILDS,
    _USER_MEMORIES_TABLE_BODY,
    _VOICE_PROFILE_PATH_COLUMNS as _VOICE_PROFILE_PATH_COLUMNS,
    _LegacyCascadeRebuild as _LegacyCascadeRebuild,
    _add_column_if_missing as _add_column_if_missing,
    _ensure_table_columns,
    _get_table_columns as _get_table_columns,
    _initial_audio_retention_minutes as _initial_audio_retention_minutes,
    _moved_engine_voice_path as _moved_engine_voice_path,
    _portable_voice_path as _portable_voice_path,
    _read_console_token_file as _read_console_token_file,
    _save_console_token_file as _save_console_token_file,
    auto_heal_voice_profiles as auto_heal_voice_profiles,
)
from galgame2voice.database.schema_seeds import (
    _seed_v1_defaults,
    init_schema_and_seeds as init_schema_and_seeds,
)
from galgame2voice.database.session import (
    get_schema_version,
    set_schema_version,
)

logger = logging.getLogger("galgame2voice.database.migrations")

# ==================== Schema Versioning & Migrations ====================

CURRENT_SCHEMA_VERSION = 7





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

    await _seed_v1_defaults(conn)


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
            ("picture", "TEXT NOT NULL DEFAULT ''"),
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
    await _ensure_table_columns(
        conn,
        "settings",
        [("voice_readings", "TEXT NOT NULL DEFAULT '[]'"), ("voice_keep_days", "INTEGER NOT NULL DEFAULT 7")],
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
    # Lines the player starred. Text and voice are copies, so they outlive the chat and the voice cache.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS saved_lines (
            message_id INTEGER NOT NULL,
            line_index INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            character_name TEXT NOT NULL DEFAULT '',
            zh TEXT NOT NULL DEFAULT '',
            ja TEXT NOT NULL DEFAULT '',
            audio_file TEXT NOT NULL DEFAULT '',
            said_at TIMESTAMP,
            saved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (message_id, line_index)
        );
    """)
    # Characters that were deleted, and the chats they had: importing one again gives it its old id back.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS deleted_profiles (
            profile_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            session_ids TEXT NOT NULL DEFAULT '[]'
        );
    """)
    # What the characters wrote about a day of chatting. Kept when the chats are deleted.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS diary_entries (
            voice_profile_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            character_name TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL,
            written_at TIMESTAMP NOT NULL,
            PRIMARY KEY (voice_profile_id, day)
        );
    """)
    # What happened in a long chat before the part the model still reads, up to and with message upto_id.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS story_recaps (
            session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
            upto_id INTEGER NOT NULL,
            text TEXT NOT NULL
        );
    """)
    # Moments the player saved. Each holds a copy of the whole chat, so it outlives changes to it.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS save_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            character_name TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            last_line TEXT NOT NULL DEFAULT '',
            picture TEXT NOT NULL DEFAULT '',
            message_count INTEGER NOT NULL,
            chat_json TEXT NOT NULL,
            saved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    # Who the player is to this character, in the player's words.
    for table in ("voice_profiles", "deleted_profiles"):
        await _add_column_if_missing(conn, table, "player_role", "TEXT NOT NULL DEFAULT ''")
        # The language the player wants this character voiced in: ja or zh. text_lang belongs to the voice files.
        await _add_column_if_missing(conn, table, "voice_lang", "TEXT NOT NULL DEFAULT 'ja'")
    # Whether the token counts came from the provider, and how many it read from its cache (NULL: not told).
    await _add_column_if_missing(conn, "token_usage_metrics", "usage_reported", "INTEGER NOT NULL DEFAULT 0")
    await _add_column_if_missing(conn, "token_usage_metrics", "cached_tokens", "INTEGER")
    # The Japanese lines with which the character reads the entry aloud, once asked for.
    await _add_column_if_missing(conn, "diary_entries", "reading_json", "TEXT")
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



