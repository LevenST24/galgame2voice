"""E2E tests for galgame2voice.database.backups and sqlite_readonly_uri."""

from __future__ import annotations

import contextlib
from pathlib import Path, PureWindowsPath
import sqlite3

import pytest

from galgame2voice.database.backups import (
    _last_daily_attempt,
    create_database_backup,
    ensure_daily_database_backup,
    list_database_backups,
    restore_database,
    sqlite_readonly_uri,
    validate_backup,
)


def _create_g2v_db(db_path: Path, *, user_version: int = 7, wal: bool = True) -> None:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA user_version = {user_version}")
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT)")
        conn.execute("CREATE TABLE providers (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)")
        conn.execute("INSERT INTO settings (key, value) VALUES ('theme', 'dark')")
        conn.commit()


def test_sqlite_readonly_uri_formats_local_and_unc_paths(tmp_path: Path) -> None:
    local_db = (tmp_path / "app.db").resolve()
    uri = sqlite_readonly_uri(local_db)
    assert uri.startswith("file:///")
    assert uri.endswith("?mode=ro")

    unc = PureWindowsPath(r"\\nas\games\g2v.db")
    unc_uri = sqlite_readonly_uri(unc)
    assert unc_uri == "file:////nas/games/g2v.db?mode=ro"


def test_sqlite_readonly_uri_never_creates_or_mutates_db(tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        with contextlib.closing(sqlite3.connect(sqlite_readonly_uri(missing.resolve()), uri=True)) as conn:
            conn.execute("SELECT 1")
    assert not missing.exists()

    existing = tmp_path / "existing.db"
    _create_g2v_db(existing, wal=False)
    with contextlib.closing(sqlite3.connect(sqlite_readonly_uri(existing.resolve()), uri=True)) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO settings (key, value) VALUES ('k', 'v')")


def test_create_database_backup_wal_integrity_and_daily_skip(tmp_path: Path) -> None:
    db_path = tmp_path / "g2v.db"
    assert create_database_backup(db_path) is None

    db_path.write_bytes(b"")
    assert create_database_backup(db_path) is None

    _create_g2v_db(db_path, user_version=7, wal=True)
    # Write an uncheckpointed WAL row while another connection is open.
    with contextlib.closing(sqlite3.connect(db_path)) as writer:
        writer.execute("INSERT INTO messages (content) VALUES ('wal-only-row')")
        writer.commit()

        backup = create_database_backup(db_path, required=True)
        assert backup is not None
        assert backup.is_file()

    assert validate_backup(backup) == 7
    with contextlib.closing(sqlite3.connect(sqlite_readonly_uri(backup.resolve()), uri=True)) as conn:
        rows = conn.execute("SELECT content FROM messages").fetchall()
        assert rows == [("wal-only-row",)]
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "delete"

    # Non-required backup on the same day should skip when a valid snapshot exists.
    assert create_database_backup(db_path, required=False) is None


def test_create_database_backup_prunes_to_five_snapshots(tmp_path: Path) -> None:
    db_path = tmp_path / "g2v.db"
    _create_g2v_db(db_path)

    created = []
    for _ in range(7):
        snap = create_database_backup(db_path, required=True)
        assert snap is not None
        created.append(snap)

    listed = list_database_backups(db_path)
    assert len(listed) == 5
    assert set(listed) == set(created[-5:])


def test_validate_backup_rejects_corrupt_and_incomplete_archives(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not-a-sqlite-database" * 10)
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        validate_backup(corrupt)

    incomplete = tmp_path / "incomplete.db"
    with contextlib.closing(sqlite3.connect(incomplete)) as conn:
        conn.execute("CREATE TABLE only_one (id INTEGER PRIMARY KEY)")
        conn.commit()
    with pytest.raises(ValueError, match="Galgame2Voice"):
        validate_backup(incomplete)


def test_restore_database_and_ensure_daily_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "g2v.db"
    _create_g2v_db(db_path, user_version=5)
    backup = create_database_backup(db_path, required=True)
    assert backup is not None

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("INSERT INTO messages (content) VALUES ('after-backup')")
        conn.commit()

    with pytest.raises(ValueError, match="data/backups"):
        restore_database(db_path, tmp_path / "outside.db", max_schema_version=7)

    with pytest.raises(ValueError, match="较新的程序版本"):
        restore_database(db_path, backup, max_schema_version=4)

    preserved = restore_database(db_path, backup, max_schema_version=7)
    assert preserved.is_dir()
    assert (preserved / db_path.name).is_file()

    with contextlib.closing(sqlite3.connect(sqlite_readonly_uri(db_path.resolve()), uri=True)) as conn:
        assert conn.execute("SELECT content FROM messages").fetchall() == []

    _last_daily_attempt.clear()
    # Today's backup already exists, so ensure_daily_database_backup returns None
    # and records today's attempt so the second call also short-circuits.
    assert ensure_daily_database_backup(db_path) is None
    assert ensure_daily_database_backup(db_path) is None
