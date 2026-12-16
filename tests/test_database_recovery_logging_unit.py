from __future__ import annotations

import logging
from pathlib import Path

from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from scripts import database_recovery


def test_recover_interactively_logs_unusable_backup_and_lists_valid(
    tmp_path: Path,
    monkeypatch,
    caplog,
    capsys,
) -> None:
    db_path = tmp_path / "galgame2voice.db"
    corrupt_backup = tmp_path / "galgame2voice.db.bak_20261125_100000_000001"
    valid_backup = tmp_path / "galgame2voice.db.bak_20261125_102233_000002"
    corrupt_backup.write_bytes(b"not a sqlite db")
    valid_backup.write_bytes(b"x" * 2048)

    def fake_validate(path: Path) -> int:
        if path == corrupt_backup:
            raise RuntimeError("corrupt backup")
        return CURRENT_SCHEMA_VERSION

    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(db_path))
    monkeypatch.setattr(
        database_recovery,
        "list_database_backups",
        lambda _db: [corrupt_backup, valid_backup],
    )
    monkeypatch.setattr(database_recovery, "validate_backup", fake_validate)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")

    with caplog.at_level(logging.DEBUG, logger=database_recovery.__name__):
        rc = database_recovery.recover_interactively()

    assert rc == 0
    out = capsys.readouterr().out
    assert "1. 2026年11月25日 10:22:33  (2 KB)" in out
    assert "10:00:00" not in out
    assert any(
        record.levelno == logging.DEBUG
        and "Skipping unusable backup" in record.getMessage()
        and str(corrupt_backup) in record.getMessage()
        and "corrupt backup" in record.getMessage()
        for record in caplog.records
    )
