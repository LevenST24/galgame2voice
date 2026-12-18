"""
Helper functions for database schema migrations and voice profile self-healing.
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import NamedTuple
import aiosqlite

logger = logging.getLogger("galgame2voice.database.migrations")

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
