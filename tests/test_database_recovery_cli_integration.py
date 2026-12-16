"""Integration tests for scripts/database_recovery.py."""

import contextlib
from pathlib import Path
import sqlite3

import pytest

from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from scripts import database_recovery


def _create_sqlite_db(path: Path, schema_version: int, marker: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        for table in ("settings", "providers", "sessions", "messages"):
            conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('marker', ?)", (marker,))
        conn.execute(f"PRAGMA user_version = {int(schema_version)}")
        conn.commit()


def _read_marker(path: Path) -> str:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'marker'").fetchone()
        assert row is not None
        return str(row[0])


class TestDatabaseRecoveryHelpers:
    """Unit tests for formatting helpers in scripts/database_recovery.py."""

    def test_describe_backup_formats_timestamp_and_fallback(self) -> None:
        stamped = Path("galgame2voice.db.bak_20261125_102233_123456")
        assert database_recovery.describe_backup(stamped) == "2026年11月25日 10:22:33"

        plain = Path("manual_backup.db")
        assert database_recovery.describe_backup(plain) == "manual_backup.db"

    @pytest.mark.parametrize(
        ("size", "expected"),
        [
            (0, "1 KB"),
            (512, "1 KB"),
            (2048, "2 KB"),
            (1024 * 1024, "1.0 MB"),
            (int(1.5 * 1024 * 1024), "1.5 MB"),
        ],
    )
    def test_size_label(self, size: int, expected: str) -> None:
        assert database_recovery._size_label(size) == expected


class TestRecoverInteractivelyIntegration:
    """End-to-end CLI recovery tests against real SQLite files in tmp_path."""

    def test_no_backups_returns_nonzero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "galgame2voice.db"
        _create_sqlite_db(db_path, CURRENT_SCHEMA_VERSION, "current")
        monkeypatch.setattr(database_recovery, "get_database_path", lambda: db_path)

        code = database_recovery.recover_interactively()

        assert code == 1
        assert "没有可用的数据库备份" in capsys.readouterr().out

    def test_filters_corrupt_and_future_backups_and_restores_valid_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "galgame2voice.db"
        _create_sqlite_db(db_path, CURRENT_SCHEMA_VERSION, "corrupt-or-stale")

        corrupt_bak = tmp_path / "backups" / "galgame2voice.db.bak_20261125_100000_000001"
        corrupt_bak.parent.mkdir(parents=True, exist_ok=True)
        corrupt_bak.write_bytes(b"not a sqlite database")

        future_bak = tmp_path / "backups" / "galgame2voice.db.bak_20261125_101000_000002"
        _create_sqlite_db(future_bak, CURRENT_SCHEMA_VERSION + 10, "future")

        valid_bak = tmp_path / "backups" / "galgame2voice.db.bak_20261125_102000_000003"
        _create_sqlite_db(valid_bak, CURRENT_SCHEMA_VERSION, "good-backup")

        monkeypatch.setattr(database_recovery, "get_database_path", lambda: db_path)
        answers = iter(["1", "恢复"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

        code = database_recovery.recover_interactively()

        assert code == 0
        out = capsys.readouterr().out
        assert "1. 2026年11月25日 10:20:00" in out
        assert "2026年11月25日 10:00:00" not in out
        assert "2026年11月25日 10:10:00" not in out
        assert "恢复完成" in out
        assert _read_marker(db_path) == "good-backup"

    def test_cancel_on_empty_choice_leaves_db_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "galgame2voice.db"
        _create_sqlite_db(db_path, CURRENT_SCHEMA_VERSION, "original")
        valid_bak = tmp_path / "backups" / "galgame2voice.db.bak_20261125_102000_000003"
        _create_sqlite_db(valid_bak, CURRENT_SCHEMA_VERSION, "backup")

        monkeypatch.setattr(database_recovery, "get_database_path", lambda: db_path)
        monkeypatch.setattr("builtins.input", lambda _prompt="": "")

        assert database_recovery.recover_interactively() == 0
        assert _read_marker(db_path) == "original"

    @pytest.mark.parametrize("bad_choice", ["0", "2", "abc"])
    def test_invalid_choice_returns_nonzero_and_leaves_db_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_choice: str
    ) -> None:
        db_path = tmp_path / "galgame2voice.db"
        _create_sqlite_db(db_path, CURRENT_SCHEMA_VERSION, "original")
        valid_bak = tmp_path / "backups" / "galgame2voice.db.bak_20261125_102000_000003"
        _create_sqlite_db(valid_bak, CURRENT_SCHEMA_VERSION, "backup")

        monkeypatch.setattr(database_recovery, "get_database_path", lambda: db_path)
        monkeypatch.setattr("builtins.input", lambda _prompt="": bad_choice)

        assert database_recovery.recover_interactively() == 1
        assert _read_marker(db_path) == "original"

    def test_declining_confirmation_cancels_without_modifying_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "galgame2voice.db"
        _create_sqlite_db(db_path, CURRENT_SCHEMA_VERSION, "original")
        valid_bak = tmp_path / "backups" / "galgame2voice.db.bak_20261125_102000_000003"
        _create_sqlite_db(valid_bak, CURRENT_SCHEMA_VERSION, "backup")

        monkeypatch.setattr(database_recovery, "get_database_path", lambda: db_path)
        answers = iter(["1", "no"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

        assert database_recovery.recover_interactively() == 0
        assert _read_marker(db_path) == "original"

    def test_restore_failure_returns_nonzero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db_path = tmp_path / "galgame2voice.db"
        _create_sqlite_db(db_path, CURRENT_SCHEMA_VERSION, "original")
        valid_bak = tmp_path / "backups" / "galgame2voice.db.bak_20261125_102000_000003"
        _create_sqlite_db(valid_bak, CURRENT_SCHEMA_VERSION, "backup")

        monkeypatch.setattr(database_recovery, "get_database_path", lambda: db_path)
        answers = iter(["1", "恢复"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

        def fail_restore(*_args: object, **_kwargs: object) -> Path:
            raise OSError("disk full")

        monkeypatch.setattr(database_recovery, "restore_database", fail_restore)

        assert database_recovery.recover_interactively() == 1
        assert "恢复未完成：disk full" in capsys.readouterr().out
