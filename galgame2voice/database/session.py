"""
Database session and connection management for galgame2voice.
Enforces WAL mode, foreign keys, and async connection management via aiosqlite.
"""

import asyncio
import logging
import os
import sqlite3
import weakref
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

import aiosqlite

from galgame2voice.database.transactions import (
    _ConnImmTxLockFinalizer as _ConnImmTxLockFinalizer,
    _ImmediateTransactionContext as _ImmediateTransactionContext,
    _get_conn_imm_tx_lock as _get_conn_imm_tx_lock,
    _loop_conn_imm_tx_locks as _loop_conn_imm_tx_locks,
    _run_uncancellable as _run_uncancellable,
    immediate_transaction as immediate_transaction,
)

logger = logging.getLogger("galgame2voice.database.session")


DEFAULT_DB_PATH = "data/galgame2voice.db"
_init_lock = asyncio.Lock()
# journal_mode=WAL is persistent in the database file; remember paths already
# in WAL so per-connection setup skips the (lock-taking) SET.
_wal_confirmed_paths: set[str] = set()
_MAX_WAL_CONFIRMED_PATHS = 512
# Parent directories already created/confirmed for SQLite files so get_db()
# avoids hopping to a worker thread for os.makedirs on every query.
_ensured_parent_dirs: set[str] = set()
_MAX_ENSURED_PARENT_DIRS = 512


def _is_special_sqlite_path(path: str) -> bool:
    return path == ":memory:" or path.startswith("file:")


def _normalize_db_path(resolved_path: str) -> tuple[str, str, str]:
    """Returns (normalized_path, parent_dir, normalized_parent_dir) without disk I/O."""
    absolute_path = os.path.abspath(resolved_path)
    normalized_path = os.path.normcase(absolute_path)
    parent_dir = os.path.dirname(absolute_path)
    parent_key = os.path.normcase(parent_dir) if parent_dir else ""
    return normalized_path, parent_dir, parent_key


def get_database_path() -> str:
    """Resolve database path from environment or defaults."""
    env_path = os.getenv("GALGAME2VOICE_DB_PATH") or os.getenv("GALGAME_DB_PATH")
    if env_path:
        return env_path
    try:
        from galgame2voice.config import get_settings
        return str(get_settings().db_path)
    except Exception:
        return DEFAULT_DB_PATH


async def configure_connection(
    conn: aiosqlite.Connection,
    resolved_path: str | None = None,
    *,
    normalized_path: str | None = None,
) -> None:
    """Configure SQLite pragmas for performance and data integrity."""
    conn.row_factory = aiosqlite.Row
    key = normalized_path
    if key is None and resolved_path and not _is_special_sqlite_path(resolved_path):
        key, _, _ = _normalize_db_path(resolved_path)
    if key is None or key not in _wal_confirmed_paths:
        mode = (await (await conn.execute("PRAGMA journal_mode;")).fetchone())[0]
        if str(mode).lower() != "wal":
            await conn.execute("PRAGMA journal_mode = WAL;")
        if key is not None:
            if len(_wal_confirmed_paths) >= _MAX_WAL_CONFIRMED_PATHS:
                _wal_confirmed_paths.clear()
            _wal_confirmed_paths.add(key)
    await conn.executescript(
        "PRAGMA foreign_keys = ON; "
        "PRAGMA busy_timeout = 5000; "
        "PRAGMA synchronous = NORMAL; "
        "PRAGMA cache_size = -64000; "
        "PRAGMA temp_store = MEMORY; "
        "PRAGMA mmap_size = 268435456;"
    )
_loop_db_write_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = weakref.WeakKeyDictionary()

def _get_db_write_lock(db_path: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _loop_db_write_locks.get(loop)
    if locks is None:
        locks = {}
        _loop_db_write_locks[loop] = locks
    norm_key = os.path.normcase(os.path.abspath(db_path)) if db_path and db_path != "default" else db_path
    lock = locks.get(norm_key)
    if lock is None:
        lock = asyncio.Lock()
        locks[norm_key] = lock
    return lock


@asynccontextmanager
async def get_db(db_path: str | Path | None = None) -> AsyncGenerator[aiosqlite.Connection, None]:
    """Async context manager yielding an active, configured aiosqlite connection."""
    resolved_path = str(db_path) if db_path is not None else get_database_path()
    is_special = _is_special_sqlite_path(resolved_path)
    parent_dir = ""
    parent_key: str | None = None
    if is_special:
        normalized_path = resolved_path
    else:
        normalized_path, parent_dir, normalized_parent = _normalize_db_path(resolved_path)
        if parent_dir:
            parent_key = normalized_parent
            if parent_key not in _ensured_parent_dirs:
                await asyncio.to_thread(os.makedirs, parent_dir, exist_ok=True)
                if len(_ensured_parent_dirs) >= _MAX_ENSURED_PARENT_DIRS:
                    _ensured_parent_dirs.clear()
                _ensured_parent_dirs.add(parent_key)

    try:
        conn = await aiosqlite.connect(resolved_path, timeout=30.0)
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        if not parent_dir or parent_key is None or parent_key not in _ensured_parent_dirs:
            raise
        _ensured_parent_dirs.discard(parent_key)
        await asyncio.to_thread(os.makedirs, parent_dir, exist_ok=True)
        _ensured_parent_dirs.add(parent_key)
        conn = await aiosqlite.connect(resolved_path, timeout=30.0)

    try:
        conn._db_path = normalized_path
        await configure_connection(
            conn,
            resolved_path,
            normalized_path=None if is_special else normalized_path,
        )
        yield conn
    finally:
        await conn.close()


async def get_schema_version(conn: aiosqlite.Connection) -> int:
    """Returns the current database schema version via SQLite PRAGMA user_version."""
    cursor = await conn.execute("PRAGMA user_version;")
    row = await cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


async def set_schema_version(conn: aiosqlite.Connection, version: int) -> None:
    """Sets the database schema version via SQLite PRAGMA user_version."""
    await conn.execute(f"PRAGMA user_version = {int(version)};")


def _damaged_database_error(path: Path) -> RuntimeError:
    """The startup error for a database file SQLite cannot read (a plain DatabaseError)."""
    return RuntimeError(
        f"数据库文件已损坏，无法打开：{path}。原文件未修改。"
        "请关闭本窗口，双击「数据恢复.bat」从自动备份恢复"
        f"（备份在 {path.parent / 'backups'}）。"
    )


def _app_version_marker(resolved_path: Path) -> Path:
    """Holds the app version that last finished starting on this database."""
    return resolved_path.with_name(resolved_path.name + ".app_version")


def _backup_database_sync(resolved_path: Path) -> None:
    """Back up committed WAL contents before migration or a version upgrade, or once per day."""
    from contextlib import closing
    from galgame2voice import __version__
    from galgame2voice.database.backups import _open_readonly, create_database_backup
    from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION

    if not resolved_path.is_file() or resolved_path.stat().st_size == 0:
        return
    # An invalid database must fail startup visibly, never replace a good backup.
    try:
        with closing(_open_readonly(resolved_path)) as reader:
            version = int(reader.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.DatabaseError as exc:
        if type(exc) is not sqlite3.DatabaseError:
            raise
        raise _damaged_database_error(resolved_path) from exc
    if version > CURRENT_SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库来自较新的版本（数据库版本 {version}，当前程序最高支持 {CURRENT_SCHEMA_VERSION}），"
            "请使用对应的新版本程序，原数据已保留。"
        )
    # Most upgrades add columns without raising user_version, so also compare app versions.
    try:
        upgrading = _app_version_marker(resolved_path).read_text(encoding="utf-8").strip() != __version__
    except OSError:
        upgrading = True
    create_database_backup(resolved_path, required=upgrading or version < CURRENT_SCHEMA_VERSION)


async def init_db(db_path: str | Path | None = None) -> None:
    """Initialize schema with concurrency guards and a threaded pre-migration backup."""
    from galgame2voice import __version__
    from galgame2voice.database.crud import init_schema_and_seeds

    async with _init_lock:
        resolved_path = Path(db_path or get_database_path())
        await asyncio.to_thread(_backup_database_sync, resolved_path)
        max_retries = 5
        for attempt in range(max_retries):
            try:
                async with get_db(db_path) as conn:
                    await init_schema_and_seeds(conn)
                break
            except (sqlite3.OperationalError, aiosqlite.OperationalError) as e:
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    if attempt == max_retries - 1:
                        raise
                    await asyncio.sleep(0.05 * (2 ** attempt))
                else:
                    raise
            except sqlite3.DatabaseError as exc:
                # Only SQLite's own "not a database"/"malformed" errors; an
                # IntegrityError from a migration is a bug, not a damaged file.
                if type(exc) is not sqlite3.DatabaseError:
                    raise
                raise _damaged_database_error(resolved_path) from exc
        try:
            await asyncio.to_thread(
                _app_version_marker(resolved_path).write_text,
                __version__,
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Could not record the app version next to the database: %s", exc)

