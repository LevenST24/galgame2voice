"""Unit tests for scripts/database_recovery.py."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest

from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from scripts import database_recovery


def _create_sqlite_file(path: Path, size_padding: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS sample (id INTEGER PRIMARY KEY, note TEXT)")
        if size_padding > 0:
            conn.execute("INSERT INTO sample (note) VALUES (?)", ("x" * size_padding,))
        conn.commit()


def test_describe_backup_parses_timestamp_and_falls_back() -> None:
    stamped = Path("galgame2voice.db.bak_20261125_102233_123456")
    assert database_recovery.describe_backup(stamped) == "2026年11月25日 10:22:33"

    plain = Path("manual_backup.db")
    assert database_recovery.describe_backup(plain) == "manual_backup.db"


def test_size_label_formats_kb_and_mb() -> None:
    assert database_recovery._size_label(512) == "1 KB"
    assert database_recovery._size_label(4096) == "4 KB"
    assert database_recovery._size_label(2 * 1024 * 1024) == "2.0 MB"


def test_recover_interactively_returns_1_when_no_usable_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "galgame2voice.db"
    _create_sqlite_file(db_path)

    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(db_path))
    monkeypatch.setattr(database_recovery, "list_database_backups", lambda _p: [])

    code = database_recovery.recover_interactively()
    assert code == 1
    assert "没有可用的数据库备份" in capsys.readouterr().out


def test_recover_interactively_skips_newer_schema_and_corrupt_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "galgame2voice.db"
    _create_sqlite_file(db_path)
    newer = tmp_path / "galgame2voice.db.bak_20261125_102233_000001"
    broken = tmp_path / "galgame2voice.db.bak_20261125_102234_000001"
    _create_sqlite_file(newer)
    _create_sqlite_file(broken)

    def fake_validate(candidate: Path) -> int:
        if candidate == newer:
            return CURRENT_SCHEMA_VERSION + 1
        raise ValueError("corrupt")

    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(db_path))
    monkeypatch.setattr(database_recovery, "list_database_backups", lambda _p: [newer, broken])
    monkeypatch.setattr(database_recovery, "validate_backup", fake_validate)

    assert database_recovery.recover_interactively() == 1
    assert "没有可用的数据库备份" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("inputs", "expected_code", "expected_snippet"),
    [
        ([""], 0, "已取消，原文件未修改。"),
        (["99"], 1, "序号无效，原文件未修改。"),
        (["abc"], 1, "序号无效，原文件未修改。"),
        (["1", "no"], 0, "已取消，原文件未修改。"),
    ],
)
def test_recover_interactively_handles_cancel_and_invalid_choice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    inputs: list[str],
    expected_code: int,
    expected_snippet: str,
) -> None:
    db_path = tmp_path / "galgame2voice.db"
    backup = tmp_path / "galgame2voice.db.bak_20261125_102233_000001"
    _create_sqlite_file(db_path)
    _create_sqlite_file(backup)

    it = iter(inputs)
    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(db_path))
    monkeypatch.setattr(database_recovery, "list_database_backups", lambda _p: [backup])
    monkeypatch.setattr(database_recovery, "validate_backup", lambda _p: CURRENT_SCHEMA_VERSION)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(it))

    assert database_recovery.recover_interactively() == expected_code
    assert expected_snippet in capsys.readouterr().out


def test_recover_interactively_succeeds_and_handles_restore_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "galgame2voice.db"
    backup = tmp_path / "galgame2voice.db.bak_20261125_102233_000001"
    preserved = tmp_path / "galgame2voice.db.before_restore"
    _create_sqlite_file(db_path)
    _create_sqlite_file(backup)

    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(db_path))
    monkeypatch.setattr(database_recovery, "list_database_backups", lambda _p: [backup])
    monkeypatch.setattr(database_recovery, "validate_backup", lambda _p: CURRENT_SCHEMA_VERSION)

    ok_inputs = iter(["1", "恢复"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(ok_inputs))
    monkeypatch.setattr(
        database_recovery,
        "restore_database",
        lambda _db, _sel, max_schema_version: preserved,
    )
    assert database_recovery.recover_interactively() == 0
    assert "恢复完成" in capsys.readouterr().out

    err_inputs = iter(["1", "恢复"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(err_inputs))

    def fail_restore(_db: Path, _sel: Path, max_schema_version: int) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(database_recovery, "restore_database", fail_restore)
    assert database_recovery.recover_interactively() == 1
    assert "恢复未完成：disk full" in capsys.readouterr().out
