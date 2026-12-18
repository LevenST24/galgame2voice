from __future__ import annotations

import asyncio
from contextlib import closing
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import time
from types import SimpleNamespace

import pytest

from galgame2voice.database import backups, commit_hooks


def _create_valid_db(path: Path, *, user_version: int = 5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE providers (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY)")
        conn.execute(f"PRAGMA user_version = {user_version}")
        conn.commit()


@pytest.fixture(autouse=True)
def _clear_daily_attempt_cache():
    backups._last_daily_attempt.clear()
    yield
    backups._last_daily_attempt.clear()


# ---------------------------------------------------------------------------
# backups.py
# ---------------------------------------------------------------------------


def test_sqlite_readonly_uri_local_and_unc():
    local_uri = backups.sqlite_readonly_uri(PureWindowsPath(r"C:\data\app.db"))
    assert local_uri == "file:///C:/data/app.db?mode=ro"

    unc_uri = backups.sqlite_readonly_uri(PureWindowsPath(r"\\nas\games\app.db"))
    assert unc_uri == "file:////nas/games/app.db?mode=ro"


def test_validate_backup_valid_missing_tables_and_corrupt(tmp_path):
    valid = tmp_path / "valid.db"
    _create_valid_db(valid, user_version=12)
    assert backups.validate_backup(valid) == 12

    incomplete = tmp_path / "incomplete.db"
    with closing(sqlite3.connect(incomplete)) as conn:
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY)")
        conn.commit()
    with pytest.raises(ValueError, match="Galgame2Voice"):
        backups.validate_backup(incomplete)

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    with pytest.raises(sqlite3.DatabaseError):
        backups.validate_backup(corrupt)


def test_create_database_backup_missing_or_empty_returns_none(tmp_path):
    missing = tmp_path / "missing.db"
    assert backups.create_database_backup(missing) is None

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert backups.create_database_backup(empty) is None


def test_create_database_backup_skips_same_day_unless_required_and_prunes_to_five(tmp_path):
    db = tmp_path / "app.db"
    _create_valid_db(db, user_version=3)

    first = backups.create_database_backup(db)
    assert first is not None and first.is_file()
    assert backups.validate_backup(first) == 3

    # Normal startup skips when today's valid backup already exists
    assert backups.create_database_backup(db, required=False) is None

    # Required backups always create a new snapshot and prune to 5
    for _ in range(6):
        created = backups.create_database_backup(db, required=True)
        assert created is not None

    listed = backups.list_database_backups(db)
    assert len(listed) == 5
    assert listed == sorted(listed, reverse=True)


def test_create_database_backup_failure_required_vs_optional(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    _create_valid_db(db)

    def boom(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(backups, "_snapshot", boom)

    assert backups.create_database_backup(db, required=False) is None
    with pytest.raises(RuntimeError, match="无法建立升级前的数据备份"):
        backups.create_database_backup(db, required=True)


def test_remove_stale_copies_deletes_old_and_keeps_fresh(tmp_path):
    db = tmp_path / "app.db"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    old_pending = backup_dir / ".pending_old"
    fresh_pending = backup_dir / ".pending_fresh"
    old_restore = tmp_path / ".restore_old"
    fresh_restore = tmp_path / ".restore_fresh"

    for p in (old_pending, fresh_pending, old_restore, fresh_restore):
        p.write_bytes(b"x")

    stale_time = time.time() - backups._STALE_COPY_SECONDS - 60
    os.utime(old_pending, (stale_time, stale_time))
    os.utime(old_restore, (stale_time, stale_time))

    backups._remove_stale_copies(db)

    assert not old_pending.exists()
    assert not old_restore.exists()
    assert fresh_pending.exists()
    assert fresh_restore.exists()


def test_ensure_daily_database_backup_runs_once_per_day(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    _create_valid_db(db)
    calls = []

    def fake_create(path: Path, *, required: bool = False):
        calls.append((path, required))
        return tmp_path / "backups" / "fake.bak"

    monkeypatch.setattr(backups, "create_database_backup", fake_create)

    assert backups.ensure_daily_database_backup(db) is not None
    assert backups.ensure_daily_database_backup(db) is None
    assert len(calls) == 1


def test_restore_database_validation_happy_path_and_rollback(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    _create_valid_db(db, user_version=4)
    bak = backups.create_database_backup(db, required=True)
    assert bak is not None

    # Unlisted backup rejected
    outside = tmp_path / "outside.db"
    _create_valid_db(outside, user_version=4)
    with pytest.raises(ValueError, match="data/backups"):
        backups.restore_database(db, outside, max_schema_version=10)

    # Newer schema version rejected
    with pytest.raises(ValueError, match="较新的程序版本"):
        backups.restore_database(db, bak, max_schema_version=3)

    # Happy path with -wal and -shm present
    wal = tmp_path / "app.db-wal"
    shm = tmp_path / "app.db-shm"
    wal.write_bytes(b"wal")
    shm.write_bytes(b"shm")

    preserved = backups.restore_database(db, bak, max_schema_version=10)
    assert preserved.is_dir()
    assert (preserved / "app.db").is_file()
    assert (preserved / "app.db-wal").is_file()
    assert (preserved / "app.db-shm").is_file()
    assert not wal.exists()
    assert not shm.exists()
    assert backups.validate_backup(db) == 4
    assert list(tmp_path.glob(".restore_*")) == []

    # Rollback on failure during os.replace
    real_replace = os.replace
    replace_calls = 0

    def failing_replace(src, dst):
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 2:
            raise OSError("replace failed")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError, match="replace failed"):
        backups.restore_database(db, bak, max_schema_version=10)
    # Original db was restored back
    assert db.is_file()
    assert list(tmp_path.glob(".restore_*")) == []


# ---------------------------------------------------------------------------
# commit_hooks.py
# ---------------------------------------------------------------------------


async def test_after_commit_requires_current_task_immediate_tx():
    conn = SimpleNamespace()
    with pytest.raises(RuntimeError, match="immediate transaction"):
        commit_hooks.after_commit(conn, lambda: None)

    conn._imm_tx_lock_owner = asyncio.current_task()
    conn._imm_tx_depth = 0
    with pytest.raises(RuntimeError, match="immediate transaction"):
        commit_hooks.after_commit(conn, lambda: None)


async def test_commit_hooks_mark_discard_dedup_and_error_isolation():
    conn = SimpleNamespace(
        _imm_tx_lock_owner=asyncio.current_task(),
        _imm_tx_depth=1,
    )
    events: list[str] = []

    assert commit_hooks.callback_mark(conn) == 0
    commit_hooks.after_commit(conn, lambda: events.append("first"))
    mark = commit_hooks.callback_mark(conn)
    assert mark == 1

    # Savepoint rollback discards callbacks added after mark
    commit_hooks.after_commit(conn, lambda: events.append("rolled_back"))
    commit_hooks.discard_callbacks(conn, mark)
    assert commit_hooks.callback_mark(conn) == 1

    # Keyed deduplication (first wins) + unkeyed + exception isolation
    commit_hooks.after_commit(conn, lambda: events.append("keyed_1"), key="k1")
    commit_hooks.after_commit(conn, lambda: events.append("keyed_2"), key="k1")

    def failing_cb():
        raise RuntimeError("boom")

    commit_hooks.after_commit(conn, failing_cb)
    commit_hooks.after_commit(conn, lambda: events.append("after_error"))

    commit_hooks.notify_committed(conn)
    assert events == ["first", "keyed_1", "after_error"]
    assert commit_hooks.callback_mark(conn) == 0
