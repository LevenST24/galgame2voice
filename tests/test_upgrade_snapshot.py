"""A version upgrade takes its own database snapshot even when today's daily one exists."""

from contextlib import closing
import sqlite3

import aiosqlite
import pytest

from galgame2voice.database import backups, session
from galgame2voice.database.migrations import init_schema_and_seeds


@pytest.mark.asyncio
async def test_version_upgrade_takes_its_own_snapshot_after_todays_daily_one(tmp_path):
    database = tmp_path / "chat.db"
    # A database an older version opened this morning: same user_version, no package_id yet.
    async with aiosqlite.connect(database) as conn:
        await init_schema_and_seeds(conn)
        await conn.execute("ALTER TABLE voice_profiles DROP COLUMN package_id")
        await conn.commit()
    morning = backups.create_database_backup(database)
    assert morning

    await session.init_db(database)
    snapshots = sorted(backups.list_database_backups(database))
    assert len(snapshots) == 2 and snapshots[0] == morning
    with closing(sqlite3.connect(snapshots[1])) as before_upgrade:
        assert "package_id" not in {row[1] for row in before_upgrade.execute("PRAGMA table_info(voice_profiles)")}

    await session.init_db(database)
    assert sorted(backups.list_database_backups(database)) == snapshots


@pytest.mark.asyncio
async def test_new_install_takes_no_upgrade_snapshot(tmp_path):
    database = tmp_path / "chat.db"
    await session.init_db(database)
    assert backups.list_database_backups(database) == []
