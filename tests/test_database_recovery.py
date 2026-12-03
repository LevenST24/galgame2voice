"""Database snapshots, recovery, damaged-file startup and schema migrations."""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import shutil
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from galgame2voice.database import backups, migrations, session
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from galgame2voice.database.session import get_db, get_schema_version, init_db, set_schema_version
from galgame2voice.services import audio_cleaner
from scripts import database_recovery, desktop_entry, desktop_instance


def database_fixture(path, *, version=CURRENT_SCHEMA_VERSION):
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE settings (id INTEGER); CREATE TABLE providers (id TEXT); "
                       "CREATE TABLE sessions (id TEXT); CREATE TABLE messages (content TEXT);")
    conn.execute(f"PRAGMA user_version={version}")
    conn.commit()
    return conn


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "chat.db"
    database_fixture(path).close()
    return path


def test_snapshot_includes_uncheckpointed_commits(tmp_path):
    database = tmp_path / "中文 ! chat.db"
    with closing(database_fixture(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO messages VALUES ('latest committed message')")
        writer.commit()
        with closing(sqlite3.connect(database.as_uri() + "?immutable=1", uri=True)) as main_only:
            assert main_only.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)
        snapshot = backups.create_database_backup(database, required=True)
        with closing(sqlite3.connect(snapshot)) as restored:
            assert restored.execute("SELECT content FROM messages").fetchone() == ("latest committed message",)
            assert restored.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_daily_backup_dedup_and_required_upgrade_snapshot(database):
    first = backups.create_database_backup(database)
    assert first
    assert backups.create_database_backup(database) is None
    assert backups.create_database_backup(database, required=True) != first
    assert len(backups.list_database_backups(database)) == 2


def test_retention_preserves_latest_five_and_recovery_originals(tmp_path, database):
    preservation = tmp_path / "backups" / "before_restore_original"
    preservation.mkdir(parents=True)
    (preservation / "chat.db").write_bytes(b"preserved original")
    snapshots = [backups.create_database_backup(database, required=True) for _ in range(7)]
    assert set(backups.list_database_backups(database)) == set(snapshots[-5:])
    assert (preservation / "chat.db").read_bytes() == b"preserved original"


def test_snapshots_in_one_clock_tick_keep_both(database, monkeypatch):
    tick = datetime(2026, 10, 22, 4, 25, 22, 880826)
    # A coarse Windows clock: both snapshots read the same time until it advances.
    readings = iter([tick] * 4 + [tick + timedelta(milliseconds=2)])

    class CoarseClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(readings)

    monkeypatch.setattr(backups, "datetime", CoarseClock)
    first = backups.create_database_backup(database, required=True)
    second = backups.create_database_backup(database, required=True)
    assert first != second
    assert backups.list_database_backups(database) == [second, first]


@pytest.mark.parametrize("required", [False, True])
# A clock once set ahead and then corrected; or a correct clock that falls back (CMOS reset).
@pytest.mark.parametrize("earlier, later", [(datetime(2027, 6, 1, 12), datetime(2026, 12, 3, 12)),
                                            (datetime(2026, 11, 1, 12), datetime(2020, 1, 1, 12))])
def test_new_snapshot_survives_snapshots_dated_after_it(tmp_path, monkeypatch, required, earlier, later):
    database = tmp_path / "chat.db"
    database_fixture(database).close()

    class Clock(datetime):
        current = earlier

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(backups, "datetime", Clock)
    for day in range(5):
        Clock.current = earlier + timedelta(days=day)
        assert backups.create_database_backup(database, required=True)
    for day in range(3):
        Clock.current = later + timedelta(days=day)
        assert backups.create_database_backup(database, required=required).exists()
    assert len(backups.list_database_backups(database)) == 5


@pytest.mark.parametrize("required", [False, True])
def test_failed_backup_does_not_prune_valid_snapshots(database, monkeypatch, required):
    original = backups.create_database_backup(database, required=True)
    before = original.read_bytes()
    # Remove the daily suffix from this valid backup so the daily branch runs.
    original = original.rename(original.with_name("chat.db.bak_old"))

    def denied(_source, destination):
        destination.write_bytes(b"incomplete")
        raise PermissionError("write denied")

    monkeypatch.setattr(backups, "_snapshot", denied)
    if required:
        with pytest.raises(RuntimeError, match="停止升级"):
            backups.create_database_backup(database, required=True)
    else:
        assert backups.create_database_backup(database) is None
    assert backups.list_database_backups(database) == [original]
    assert original.read_bytes() == before
    assert not list(original.parent.glob(".pending_*"))


def test_snapshot_and_restore_copies_left_by_a_closed_window_are_removed(tmp_path):
    """Closing the window mid-snapshot leaves a full database copy nothing else removes."""
    database = tmp_path / "chat.db"
    database_fixture(database).close()
    assert backups.create_database_backup(database)
    hour_ago = datetime.now().timestamp() - 3700
    stale = [tmp_path / "backups" / ".pending_deadbeef", tmp_path / ".restore_deadbeef"]
    for leftover in stale:
        leftover.write_bytes(b"x" * 1024)
        os.utime(leftover, (hour_ago, hour_ago))
    # A copy still being written by another snapshot or restore is left alone.
    running = [tmp_path / "backups" / ".pending_running", tmp_path / ".restore_running"]
    for copy in running:
        copy.write_bytes(b"x")
    # Today's snapshot already exists, so this is the daily check that takes no new one.
    assert backups.create_database_backup(database) is None
    assert [p for p in stale if p.exists()] == []
    assert all(copy.exists() for copy in running)
    assert len(backups.list_database_backups(database)) == 1


def test_corrupt_database_never_becomes_a_published_backup(tmp_path):
    database = tmp_path / "chat.db"
    database.write_bytes(b"broken database")
    with pytest.raises(RuntimeError, match="原数据库"):
        backups.create_database_backup(database, required=True)
    assert not backups.list_database_backups(database)
    assert database.read_bytes() == b"broken database"


def test_failed_pre_upgrade_backup_stops_migrations(tmp_path, monkeypatch):
    database = tmp_path / "chat.db"
    database_fixture(database, version=1).close()
    migrate = AsyncMock()
    monkeypatch.setattr("galgame2voice.database.crud.init_schema_and_seeds", migrate)
    monkeypatch.setattr(backups, "_snapshot", MagicMock(side_effect=PermissionError()))
    with pytest.raises(RuntimeError, match="停止升级"):
        asyncio.run(session.init_db(database))
    migrate.assert_not_called()
    with closing(sqlite3.connect(database)) as reader:
        assert reader.execute("PRAGMA user_version").fetchone() == (1,)


def test_newer_schema_is_not_modified_by_an_older_app(tmp_path):
    database = tmp_path / "chat.db"
    database_fixture(database, version=CURRENT_SCHEMA_VERSION + 1).close()
    before = database.read_bytes()
    with pytest.raises(RuntimeError, match="较新的版本"):
        session._backup_database_sync(database)
    assert database.read_bytes() == before


def test_new_day_gets_a_snapshot_and_same_day_is_checked_once(tmp_path, monkeypatch):
    monkeypatch.setattr(backups, "_last_daily_attempt", {})
    db = tmp_path / "galgame2voice.db"
    database_fixture(db).close()
    (tmp_path / "backups").mkdir()
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
    shutil.copy2(db, tmp_path / "backups" / f"{db.name}.bak_{yesterday}_120000_000000")
    created = backups.ensure_daily_database_backup(db)
    assert created is not None and datetime.now().strftime("%Y%m%d") in created.name
    assert len(list((tmp_path / "backups").glob(f"{db.name}.bak_*"))) == 2
    calls = []
    monkeypatch.setattr(backups, "create_database_backup", lambda *a, **k: calls.append(a))
    assert backups.ensure_daily_database_backup(db) is None
    assert calls == []


async def test_cleanup_loop_checks_the_daily_snapshot(monkeypatch, tmp_path):
    seen = []

    def record(path):
        seen.append(path)
        raise asyncio.CancelledError

    monkeypatch.setattr(audio_cleaner, "_cleanup_interval_seconds", lambda _configured: 0)  # the real floor is 60 s
    monkeypatch.setattr(audio_cleaner, "_run_audio_cleanup_cycle", AsyncMock(return_value=None))
    monkeypatch.setattr(backups, "ensure_daily_database_backup", record)
    await asyncio.wait_for(audio_cleaner._audio_cleanup_loop(tmp_path, 0), timeout=5)
    assert len(seen) == 1


@pytest.mark.parametrize("content", [
    b"this is not a database at all" * 40,
    b"SQLite format 3\x00" + b"\x00" * 50,
], ids=["text", "cut-header"])
def test_damaged_database_names_the_file_and_the_recovery_tool(tmp_path, content):
    database = tmp_path / "chat.db"
    database.write_bytes(content)
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(session.init_db(database))
    message = str(caught.value)
    assert "已损坏" in message and str(database) in message and "数据恢复.bat" in message
    assert database.read_bytes() == content


def test_damaged_pages_inside_a_readable_file_get_the_same_message(tmp_path):
    database = tmp_path / "chat.db"
    asyncio.run(session.init_db(database))
    data = bytearray(database.read_bytes())
    for offset in range(4096 * 2, len(data), 4096):
        data[offset:offset + 200] = b"\xff" * 200
    database.write_bytes(bytes(data))
    with pytest.raises(RuntimeError, match="已损坏") as caught:
        asyncio.run(session.init_db(database))
    assert "数据恢复.bat" in str(caught.value)


def test_a_locked_database_is_not_called_damaged(tmp_path, monkeypatch):
    database = tmp_path / "chat.db"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE t (x)")
        writer.commit()
    monkeypatch.setattr("galgame2voice.database.backups._open_readonly",
                        MagicMock(side_effect=sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        session._backup_database_sync(database)


def test_a_migration_bug_is_not_called_damaged(tmp_path, monkeypatch):
    monkeypatch.setattr("galgame2voice.database.crud.init_schema_and_seeds",
                        AsyncMock(side_effect=sqlite3.IntegrityError("UNIQUE constraint failed: t.x")))
    with pytest.raises(sqlite3.IntegrityError):
        asyncio.run(session.init_db(tmp_path / "chat.db"))


@pytest.fixture
def recovery(database):
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("INSERT INTO messages VALUES ('restore me')")
        writer.commit()
    selected = backups.create_database_backup(database, required=True)
    originals = {database: b"damaged database", Path(str(database) + "-wal"): b"original wal",
                 Path(str(database) + "-shm"): b"original shm"}
    for path, data in originals.items():
        path.write_bytes(data)
    return database, selected, originals


def _unchanged(originals):
    return all(path.read_bytes() == data for path, data in originals.items())


def test_recovery_preserves_all_originals_and_credential_files(tmp_path, recovery):
    database, selected, originals = recovery
    master = tmp_path / ".master_key"
    master.write_bytes(b"unchanged key")
    preserved = backups.restore_database(database, selected, max_schema_version=CURRENT_SCHEMA_VERSION)
    with closing(sqlite3.connect(database)) as reader:
        assert reader.execute("SELECT content FROM messages").fetchone() == ("restore me",)
    for path, data in originals.items():
        assert (preserved / path.name).read_bytes() == data
    assert master.read_bytes() == b"unchanged key"
    assert not Path(str(database) + "-wal").exists()


def test_failed_replacement_rolls_back_original_files(tmp_path, monkeypatch, recovery):
    database, selected, originals = recovery
    real_replace = backups.os.replace

    def fail_replacement(source, target):
        if Path(source).name.startswith(".restore_") and Path(target) == database:
            raise PermissionError("replacement denied")
        return real_replace(source, target)

    monkeypatch.setattr(backups.os, "replace", fail_replacement)
    with pytest.raises(PermissionError):
        backups.restore_database(database, selected, max_schema_version=CURRENT_SCHEMA_VERSION)
    assert _unchanged(originals)
    assert not list(tmp_path.glob(".restore_*"))


@pytest.mark.parametrize("kind", ["outside", "invalid", "future"])
def test_invalid_recovery_choice_never_changes_original(tmp_path, recovery, kind):
    database, selected, originals = recovery
    if kind == "outside":
        selected = tmp_path / "other.db"
        database_fixture(selected).close()
    elif kind == "invalid":
        selected.write_bytes(b"corrupt snapshot")
    else:
        with closing(sqlite3.connect(selected)) as conn:
            conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION + 1}")
    with pytest.raises((ValueError, sqlite3.Error)):
        backups.restore_database(database, selected, max_schema_version=CURRENT_SCHEMA_VERSION)
    assert _unchanged(originals)


def test_recovery_flow_lists_backups_by_time_and_cancel_does_not_restore(recovery, monkeypatch, capsys):
    database, selected, originals = recovery
    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(database))
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    assert database_recovery.recover_interactively() == 0
    assert _unchanged(originals)
    out = capsys.readouterr().out
    stamp = selected.name.rpartition(".bak_")[2]
    expected = f"{int(stamp[0:4])}年{int(stamp[4:6])}月{int(stamp[6:8])}日 {stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}"
    assert f"1. {expected}  (" in out
    assert ".bak_" not in out
    assert database_recovery.describe_backup(database.parent / "chat.db.bak_manual") == "chat.db.bak_manual"


def test_recovery_refuses_to_run_while_desktop_is_running(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: tmp_path)
    monkeypatch.setattr(desktop_entry.sys, "argv", ["app.exe", "--restore-database"])
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    owner = MagicMock()
    owner.acquire.return_value = False
    monkeypatch.setattr(desktop_instance, "DesktopInstance", lambda _root: owner)
    restore = MagicMock()
    monkeypatch.setattr(database_recovery, "recover_interactively", restore)
    assert desktop_entry.main() == 1
    restore.assert_not_called()
    owner.close.assert_called_once()


async def _scalar(conn, sql):
    return (await (await conn.execute(sql)).fetchone())[0]


async def test_connection_pragmas_and_schema_indices(tmp_path):
    db_p = tmp_path / "pragma_test.db"
    async with get_db(db_p) as conn:
        assert str(await _scalar(conn, "PRAGMA journal_mode;")).lower() == "wal"
        for pragma, expected in (("busy_timeout", 5000), ("synchronous", 1), ("cache_size", -64000), ("temp_store", 2)):
            assert await _scalar(conn, f"PRAGMA {pragma};") == expected, pragma
    await init_db(db_p)
    async with get_db(db_p) as conn:
        index_names = {r[0] for r in await (await conn.execute("SELECT name FROM sqlite_master WHERE type='index';")).fetchall()}
    assert {
        "idx_messages_session_id", "idx_messages_created_at", "idx_messages_session_created", "idx_sessions_channel",
        "idx_sessions_updated_at", "idx_sessions_user_id", "idx_sessions_voice_profile", "idx_voice_profiles_is_default",
        "idx_user_memories_user_cat", "idx_user_memories_char_key", "idx_affection_user_char",
        "idx_tts_cache_last_accessed", "idx_tts_cache_clean_text",
    } <= index_names


async def test_fresh_database_initialization_sets_version_idempotently(tmp_path):
    path = tmp_path / "fresh.db"
    async with get_db(path) as conn:
        assert await get_schema_version(conn) == 0
    for _ in range(3):
        await init_db(path)
    async with get_db(path) as conn:
        assert await get_schema_version(conn) == CURRENT_SCHEMA_VERSION >= 4
        assert await _scalar(conn, "SELECT COUNT(*) FROM providers;") >= 8
        assert await _scalar(conn, "SELECT COUNT(*) FROM voice_profiles WHERE id = 1;") == 0
        assert await _scalar(conn, "SELECT COUNT(*) FROM settings WHERE id = 1;") == 1


async def test_migration_preserves_existing_user_data(tmp_path):
    path = tmp_path / "upgrade.db"
    await init_db(path)
    async with get_db(path) as conn:
        await conn.execute("INSERT INTO sessions (id, channel, user_id) VALUES ('sess_custom', 'web', 'u1');")
        await conn.execute("INSERT INTO messages (session_id, role, content_chinese, content_japanese) "
                           "VALUES ('sess_custom', 'user', '你好夏目', 'こんにちは');")
        await conn.commit()
        await set_schema_version(conn, 2)
        assert await get_schema_version(conn) == 2
    await init_db(path)
    async with get_db(path) as conn:
        assert await get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        assert await _scalar(conn, "SELECT content_chinese FROM messages WHERE session_id = 'sess_custom';") == "你好夏目"


async def existing_database(path, *, version, cascade=False):
    await session.init_db(path)
    async with aiosqlite.connect(path) as conn:
        if cascade:
            for table in ("user_memories", "character_affection"):
                sql = await _scalar(conn, f"SELECT sql FROM sqlite_master WHERE type='table' AND name='{table}'")
                await conn.execute(f'DROP TABLE "{table}"')
                await conn.execute(sql.replace(
                    "character_id INTEGER", "character_id INTEGER REFERENCES voice_profiles(id) ON DELETE CASCADE"))
            await conn.execute("CREATE INDEX custom_memory_index ON user_memories(fact_value)")
            await conn.execute("CREATE TABLE migration_audit (record_id INTEGER)")
            await conn.execute("""CREATE TRIGGER custom_memory_trigger AFTER INSERT ON user_memories
                BEGIN INSERT INTO migration_audit VALUES (NEW.id); END""")
        await conn.executescript("""
            INSERT INTO voice_profiles (id,name,gpt_weights_path,sovits_weights_path,ref_audio_path,prompt_text)
                VALUES (9,'Demo','gpt.ckpt','sovits.pth','ref.wav','demo');
            INSERT INTO sessions (id,title) VALUES ('existing','Keep my conversation');
            INSERT INTO messages (id,session_id,role,content_chinese) VALUES (5,'existing','user','Keep my message');
            INSERT INTO user_memories (id,character_id,fact_key,fact_value,source_message_id)
                VALUES (8,9,'preference','Keep my memory',5);
            INSERT INTO character_affection (id,character_id,affection_score) VALUES (4,9,42);
            UPDATE sqlite_sequence SET seq=100 WHERE name='user_memories';
        """)
        await conn.execute(f"PRAGMA user_version={version}")
        await conn.commit()


def _assert_kept(conn, version):
    assert conn.execute("PRAGMA user_version").fetchone() == (version,)
    assert conn.execute("SELECT fact_value FROM user_memories").fetchone() == ("Keep my memory",)
    assert conn.execute("SELECT affection_score FROM character_affection").fetchone() == (42,)


async def test_existing_version_7_database_can_initialize_without_losing_records(tmp_path):
    path = tmp_path / "existing.db"
    await existing_database(path, version=7)
    with closing(sqlite3.connect(path)) as conn:
        before = conn.execute("SELECT * FROM messages").fetchall()
    await session.init_db(path)
    with closing(sqlite3.connect(path)) as conn:
        _assert_kept(conn, 7)
        assert conn.execute("SELECT * FROM messages").fetchall() == before
    assert list((tmp_path / "backups").glob("existing.db.bak_*"))


@pytest.mark.parametrize("version", [6, 7])
async def test_legacy_character_cascades_are_removed_without_losing_data(tmp_path, version):
    path = tmp_path / "legacy.db"
    await existing_database(path, version=version, cascade=True)
    await session.init_db(path)
    async with aiosqlite.connect(path) as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        assert await _scalar(conn, "PRAGMA user_version") == 7
        assert not any(row[2] == "voice_profiles"
                       for row in await (await conn.execute("PRAGMA foreign_key_list(user_memories)")).fetchall())
        await conn.execute("DELETE FROM voice_profiles WHERE id=9")
        assert await _scalar(conn, "SELECT fact_value FROM user_memories") == "Keep my memory"
        assert await _scalar(conn, "SELECT affection_score FROM character_affection") == 42
        assert await _scalar(conn, "SELECT source_message_id FROM user_memories") == 5
        assert await _scalar(conn, "SELECT seq FROM sqlite_sequence WHERE name='user_memories'") == 100
        assert await _scalar(conn, "SELECT name FROM sqlite_master WHERE name='custom_memory_index'")
        await conn.execute("INSERT INTO user_memories (character_id,fact_key,fact_value) VALUES (9,'second','new')")
        assert await _scalar(conn, "SELECT record_id FROM migration_audit ORDER BY record_id DESC LIMIT 1") == 101
        await conn.execute("DELETE FROM messages WHERE id=5")
        assert await _scalar(conn, "SELECT source_message_id FROM user_memories WHERE id=8") is None


async def test_migration_entry_point_rejects_unknown_future_schema_without_writes(tmp_path):
    path = tmp_path / "future.db"
    await existing_database(path, version=100)
    before = path.read_bytes()
    async with aiosqlite.connect(path) as conn:
        with pytest.raises(RuntimeError, match="较新的版本"):
            await migrations.init_schema_and_seeds(conn)
    assert path.read_bytes() == before


async def test_legacy_migration_rolls_back_both_tables_when_rebuild_fails(tmp_path, monkeypatch):
    path = tmp_path / "rollback.db"
    await existing_database(path, version=6, cascade=True)
    original_execute = aiosqlite.Connection.execute

    async def fail_second_rebuild(conn, sql, parameters=None):
        if sql == "DROP TABLE character_affection":
            raise sqlite3.OperationalError("simulated disk failure")
        return await original_execute(conn, sql, parameters or ())

    monkeypatch.setattr(aiosqlite.Connection, "execute", fail_second_rebuild)
    with pytest.raises(sqlite3.OperationalError, match="simulated disk failure"):
        await session.init_db(path)
    with closing(sqlite3.connect(path)) as conn:
        _assert_kept(conn, 6)
        for table in ("user_memories", "character_affection"):
            assert any(row[2] == "voice_profiles" for row in conn.execute(f"PRAGMA foreign_key_list({table})"))
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%__fk_rebuild'").fetchall()


async def test_unknown_legacy_columns_are_preserved_instead_of_discarded(tmp_path):
    path = tmp_path / "unknown-column.db"
    await existing_database(path, version=6, cascade=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE user_memories ADD COLUMN custom_note TEXT")
        conn.execute("UPDATE user_memories SET custom_note='Keep my extra field'")
        conn.commit()
    with pytest.raises(RuntimeError, match="无法安全迁移"):
        await session.init_db(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (6,)
        assert conn.execute("SELECT custom_note FROM user_memories").fetchone() == ("Keep my extra field",)
