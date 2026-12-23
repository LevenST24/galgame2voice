"""The player's database: snapshots, recovery, damaged files, upgrades and interrupted writes."""

import asyncio
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
import os
from pathlib import Path, PureWindowsPath
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import backups, crud, migrations
from galgame2voice.database.commit_hooks import after_commit
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_database_path, get_db, immediate_transaction, init_db
from scripts import database_recovery


def small_database(path, *, version=CURRENT_SCHEMA_VERSION):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("CREATE TABLE settings (id INTEGER); CREATE TABLE providers (id TEXT); "
                           "CREATE TABLE sessions (id TEXT); CREATE TABLE messages (content TEXT);")
        conn.execute("INSERT INTO messages VALUES ('restore me')")
        conn.execute(f"PRAGMA user_version={version}")
        conn.commit()
    return path


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(backups, "_last_daily_attempt", {})
    return small_database(tmp_path / "中文 ! chat.db")


def read(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def test_snapshot_includes_messages_still_in_the_write_ahead_log(database):
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO messages VALUES ('latest')")
        writer.commit()
        snapshot = backups.create_database_backup(database, required=True)
    assert read(snapshot, "SELECT content FROM messages") == [("restore me",), ("latest",)]
    assert read(snapshot, "PRAGMA quick_check") == [("ok",)]


def test_one_snapshot_a_day_plus_upgrade_snapshots_and_only_five_are_kept(tmp_path, database):
    originals = tmp_path / "backups" / "before_restore_original"
    originals.mkdir(parents=True)
    (originals / "chat.db").write_bytes(b"preserved original")
    first = backups.ensure_daily_database_backup(database)
    assert datetime.now().strftime("%Y%m%d") in first.name
    assert backups.ensure_daily_database_backup(database) is None
    assert backups.create_database_backup(database) is None
    snapshots = [backups.create_database_backup(database, required=True) for _ in range(7)]
    assert backups.list_database_backups(database) == snapshots[:-6:-1]
    assert (originals / "chat.db").read_bytes() == b"preserved original"
    for empty in (tmp_path / "missing.db", tmp_path / "empty.db"):
        assert backups.create_database_backup(empty) is None
        empty.write_bytes(b"")
        assert backups.create_database_backup(empty) is None


@pytest.mark.parametrize("required", [False, True])
def test_new_snapshot_survives_snapshots_dated_after_it(database, monkeypatch, required):
    class Clock(datetime):
        current = datetime(2027, 6, 1, 12)

        @classmethod
        def now(cls, tz=None):
            cls.current += timedelta(milliseconds=2)
            return cls.current

    monkeypatch.setattr(backups, "datetime", Clock)
    for start, needed in ((datetime(2027, 6, 1, 12), True), (datetime(2026, 12, 3, 12), required)):
        for day in range(5):
            Clock.current = start + timedelta(days=day)
            assert backups.create_database_backup(database, required=needed).exists()
    assert len(backups.list_database_backups(database)) == 5


@pytest.mark.parametrize("required", [False, True])
def test_failed_snapshot_keeps_the_older_ones(database, monkeypatch, required):
    original = backups.create_database_backup(database, required=True)
    original = original.rename(original.with_name(f"{database.name}.bak_old"))

    def denied(_source, destination):
        destination.write_bytes(b"incomplete")
        raise PermissionError("write denied")

    monkeypatch.setattr(backups, "_snapshot", denied)
    with pytest.raises(RuntimeError, match="停止升级") if required else nullcontext():
        assert backups.create_database_backup(database, required=required) is None
    assert backups.list_database_backups(database) == [original]
    assert not list(original.parent.glob(".pending_*"))


def test_copies_left_by_a_closed_window_are_removed(tmp_path, database):
    assert backups.create_database_backup(database)
    leftovers = [tmp_path / "backups" / ".pending_old", tmp_path / ".restore_old"]
    running = [tmp_path / "backups" / ".pending_running", tmp_path / ".restore_running"]
    for copy in leftovers + running:
        copy.write_bytes(b"x")
    hour_ago = datetime.now().timestamp() - 3700
    for copy in leftovers:
        os.utime(copy, (hour_ago, hour_ago))
    assert backups.create_database_backup(database) is None
    assert [copy.exists() for copy in leftovers + running] == [False, False, True, True]


def test_database_on_a_network_share_can_be_opened_read_only():
    assert backups.sqlite_readonly_uri(PureWindowsPath(r"C:\data\a.db")) == "file:///C:/data/a.db?mode=ro"
    assert backups.sqlite_readonly_uri(PureWindowsPath(r"\\nas\games\a.db")) == "file:////nas/games/a.db?mode=ro"


@pytest.mark.parametrize("damage", ["text", "cut-header", "pages"])
def test_damaged_database_names_the_file_and_the_recovery_tool(tmp_path, damage):
    path = tmp_path / "chat.db"
    if damage == "pages":
        asyncio.run(init_db(path))
        data = bytearray(path.read_bytes())
        for offset in range(4096 * 2, len(data), 4096):
            data[offset:offset + 200] = b"\xff" * 200
        path.write_bytes(bytes(data))
    else:
        path.write_bytes({"text": b"not a database" * 40, "cut-header": b"SQLite format 3\x00" + b"\x00" * 50}[damage])
        with pytest.raises(RuntimeError, match="原数据库"):
            backups.create_database_backup(path, required=True)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="已损坏") as caught:
        asyncio.run(init_db(path))
    assert str(path) in str(caught.value) and "数据恢复.bat" in str(caught.value)
    assert path.read_bytes() == before
    assert not backups.list_database_backups(path)


async def test_locked_database_or_migration_bug_is_not_called_damaged(tmp_path, database, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(backups, "_open_readonly", MagicMock(side_effect=sqlite3.OperationalError("database is locked")))
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await init_db(database)
    monkeypatch.setattr(crud, "init_schema_and_seeds", AsyncMock(side_effect=sqlite3.IntegrityError("UNIQUE")))
    with pytest.raises(sqlite3.IntegrityError):
        await init_db(tmp_path / "new.db")


async def test_newer_database_is_not_modified_by_an_older_app(tmp_path):
    path = small_database(tmp_path / "chat.db", version=CURRENT_SCHEMA_VERSION + 1)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="较新的版本"):
        await init_db(path)
    async with aiosqlite.connect(path) as conn:
        with pytest.raises(RuntimeError, match="较新的版本"):
            await migrations.init_schema_and_seeds(conn)
    assert path.read_bytes() == before


async def test_failed_snapshot_before_an_upgrade_stops_the_upgrade(tmp_path, monkeypatch):
    path = small_database(tmp_path / "chat.db", version=1)
    monkeypatch.setattr(backups, "_snapshot", MagicMock(side_effect=PermissionError()))
    with pytest.raises(RuntimeError, match="停止升级"):
        await init_db(path)
    assert read(path, "PRAGMA user_version") == [(1,)]


@pytest.fixture
def recovery(database):
    selected = backups.create_database_backup(database, required=True)
    originals = {database: b"damaged database", Path(f"{database}-wal"): b"original wal",
                 Path(f"{database}-shm"): b"original shm"}
    for path, data in originals.items():
        path.write_bytes(data)
    return database, selected, originals


def test_recovery_restores_the_snapshot_and_keeps_every_original(tmp_path, recovery):
    database, selected, originals = recovery
    (tmp_path / ".master_key").write_bytes(b"unchanged key")
    preserved = backups.restore_database(database, selected, max_schema_version=CURRENT_SCHEMA_VERSION)
    assert read(database, "SELECT content FROM messages") == [("restore me",)]
    assert {path: (preserved / path.name).read_bytes() for path in originals} == originals
    assert (tmp_path / ".master_key").read_bytes() == b"unchanged key"


@pytest.mark.parametrize("kind", ["outside", "invalid", "other program", "future", "replace denied"])
def test_failed_recovery_never_changes_the_originals(tmp_path, monkeypatch, recovery, kind):
    database, selected, originals = recovery
    if kind == "outside":
        selected = small_database(tmp_path / "other.db")
    elif kind == "invalid":
        selected.write_bytes(b"corrupt snapshot")
    elif kind in ("other program", "future"):
        sql = "DROP TABLE messages" if kind == "other program" else f"PRAGMA user_version={CURRENT_SCHEMA_VERSION + 1}"
        with closing(sqlite3.connect(selected)) as conn:
            conn.execute(sql)
    else:
        replace = os.replace

        def denied(source, target):
            if Path(source).name.startswith(".restore_") and Path(target) == database:
                raise PermissionError("replacement denied")
            return replace(source, target)

        monkeypatch.setattr(backups.os, "replace", denied)
    with pytest.raises((ValueError, sqlite3.Error, PermissionError)):
        backups.restore_database(database, selected, max_schema_version=CURRENT_SCHEMA_VERSION)
    assert {path: path.read_bytes() for path in originals} == originals
    assert not list(tmp_path.glob(".restore_*"))


def test_recovery_tool_lists_snapshots_by_time_and_can_be_cancelled(recovery, monkeypatch, capsys):
    database, selected, originals = recovery
    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(database))
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    assert database_recovery.recover_interactively() == 0
    assert {path: path.read_bytes() for path in originals} == originals
    stamp = datetime.strptime(selected.name.rpartition(".bak_")[2][:15], "%Y%m%d_%H%M%S")
    shown = f"1. {stamp.year}年{stamp.month}月{stamp.day}日 {stamp:%H:%M:%S}  ("
    assert shown in capsys.readouterr().out


async def scalar(conn, sql):
    return (await (await conn.execute(sql)).fetchone())[0]


async def old_database(path, *, version, cascade=True):
    await init_db(path)
    async with aiosqlite.connect(path) as conn:
        for table in ("user_memories", "character_affection") if cascade else ():
            sql = await scalar(conn, f"SELECT sql FROM sqlite_master WHERE type='table' AND name='{table}'")
            await conn.execute(f'DROP TABLE "{table}"')
            await conn.execute(sql.replace(
                "character_id INTEGER", "character_id INTEGER REFERENCES voice_profiles(id) ON DELETE CASCADE"))
        await conn.executescript(f"""
            INSERT INTO voice_profiles (id,name,gpt_weights_path,sovits_weights_path,ref_audio_path,prompt_text)
                VALUES (9,'Demo','gpt.ckpt','sovits.pth','ref.wav','demo');
            INSERT INTO sessions (id,title) VALUES ('existing','Keep my conversation');
            INSERT INTO messages (id,session_id,role,content_chinese) VALUES (5,'existing','user','Keep my message');
            INSERT INTO user_memories (id,character_id,fact_key,fact_value,source_message_id)
                VALUES (8,9,'preference','Keep my memory',5);
            INSERT INTO character_affection (id,character_id,affection_score) VALUES (4,9,42);
            UPDATE sqlite_sequence SET seq=100 WHERE name='user_memories';
            PRAGMA user_version={version};
        """)
    return path


def assert_kept(path, version):
    assert read(path, "PRAGMA user_version") == [(version,)]
    assert read(path, "SELECT title, content_chinese FROM sessions JOIN messages ON session_id = sessions.id") == [
        ("Keep my conversation", "Keep my message")]
    assert read(path, "SELECT fact_value, source_message_id FROM user_memories") == [("Keep my memory", 5)]
    assert read(path, "SELECT affection_score FROM character_affection") == [(42,)]


@pytest.mark.parametrize("version,cascade", [(2, False), (6, True), (7, True), (7, False)])
async def test_old_database_is_upgraded_without_losing_anything(tmp_path, version, cascade):
    path = await old_database(tmp_path / "old.db", version=version, cascade=cascade)
    await init_db(path)
    assert_kept(path, CURRENT_SCHEMA_VERSION)
    assert backups.list_database_backups(path)
    async with get_db(path) as conn:
        await conn.execute("DELETE FROM voice_profiles WHERE id=9")
        assert await scalar(conn, "SELECT COUNT(*) FROM user_memories") == 1
        assert await scalar(conn, "SELECT COUNT(*) FROM character_affection") == 1
        await conn.execute("INSERT INTO user_memories (character_id,fact_key,fact_value) VALUES (9,'second','new')")
        assert await scalar(conn, "SELECT MAX(id) FROM user_memories") == 101
        await conn.execute("DELETE FROM messages WHERE id=5")
        assert await scalar(conn, "SELECT source_message_id FROM user_memories WHERE id=8") is None


async def test_failed_upgrade_rolls_back_everything(tmp_path, monkeypatch):
    path = await old_database(tmp_path / "rollback.db", version=6)
    execute = aiosqlite.Connection.execute

    async def failing(conn, sql, parameters=None):
        if sql == "DROP TABLE character_affection":
            raise sqlite3.OperationalError("simulated disk failure")
        return await execute(conn, sql, parameters or ())

    monkeypatch.setattr(aiosqlite.Connection, "execute", failing)
    with pytest.raises(sqlite3.OperationalError, match="simulated disk failure"):
        await init_db(path)
    assert_kept(path, 6)
    for table in ("user_memories", "character_affection"):
        assert any(row[2] == "voice_profiles" for row in read(path, f"PRAGMA foreign_key_list({table})"))
    assert not read(path, "SELECT name FROM sqlite_master WHERE name LIKE '%__fk_rebuild'")


async def test_unknown_old_columns_stop_the_upgrade_instead_of_being_dropped(tmp_path):
    path = await old_database(tmp_path / "unknown.db", version=6)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE user_memories ADD COLUMN custom_note TEXT DEFAULT 'extra'")
        conn.commit()
    with pytest.raises(RuntimeError, match="无法安全迁移"):
        await init_db(path)
    assert_kept(path, 6)
    assert read(path, "SELECT custom_note FROM user_memories") == [("extra",)]


async def test_version_upgrade_takes_its_own_snapshot_after_todays_daily_one(tmp_path):
    path = tmp_path / "chat.db"
    await init_db(path)
    assert backups.list_database_backups(path) == []  # a new install has nothing to protect
    async with aiosqlite.connect(path) as conn:
        await conn.execute("ALTER TABLE voice_profiles DROP COLUMN package_id")
        await conn.commit()
    path.with_name("chat.db.app_version").write_text("3.0.0", encoding="utf-8")
    morning = backups.create_database_backup(path)
    for _ in range(2):
        await init_db(path)
    before_upgrade, daily = backups.list_database_backups(path)
    assert daily == morning
    assert "package_id" not in {row[1] for row in read(before_upgrade, "PRAGMA table_info(voice_profiles)")}
    assert "package_id" in {row[1] for row in read(path, "PRAGMA table_info(voice_profiles)")}
    assert len(read(path, "SELECT id FROM settings")) == 1 and len(read(path, "SELECT id FROM providers")) >= 8


async def test_voice_paths_from_an_old_install_move_to_the_copied_files(tmp_path, monkeypatch):
    tails = ("characters/custom/v.ckpt", "characters/custom/v.pth", "audio/refs/v.wav")
    new_root, kept_root, gone_root = (tmp_path / name for name in ("new", "kept", "gone"))
    external = tmp_path / "game" / "audio" / "line.wav"
    for file in [external, *(root / tail for root in (new_root, kept_root) for tail in tails)]:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"x")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(new_root))
    get_settings.cache_clear()
    rows = [("gone", *(str(gone_root / tail) for tail in tails)), ("kept", *(str(kept_root / tail) for tail in tails)),
            ("mixed", str(new_root / tails[0]), tails[1], str(external))]
    async with get_db() as conn:
        await conn.executemany("INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, "
                               "ref_audio_path, prompt_text) VALUES (?, ?, ?, ?, '')", rows)
        await migrations.auto_heal_voice_profiles(conn)
        await conn.commit()
    healed = {row[0]: row[1:] for row in read(
        get_database_path(), "SELECT name, gpt_weights_path, sovits_weights_path, ref_audio_path FROM voice_profiles")}
    assert healed == {"gone": tails, "kept": tails, "mixed": (*tails[:2], str(external))}


@pytest.fixture
async def chat_db(tmp_path):
    await init_db(tmp_path / "tx.db")
    async with get_db(tmp_path / "tx.db") as conn:
        yield conn


async def say(conn, text="line"):
    return await crud.add_message(conn, MessageCreate(session_id="s", role="user", content_chinese=text))


async def said(conn):
    return [message.content_chinese for message in await crud.get_recent_messages(conn, "s", limit=50)]


async def test_nested_rollback_keeps_the_outer_write_and_its_notifications(chat_db):
    told = []
    with pytest.raises(RuntimeError, match="current task"):
        after_commit(chat_db, lambda: None)
    async with immediate_transaction(chat_db):
        after_commit(chat_db, lambda: told.append("outer"))
        with pytest.raises(RuntimeError, match="inner"):
            async with immediate_transaction(chat_db):
                await say(chat_db, "rolled back")
                after_commit(chat_db, lambda: told.append("inner"))
                raise RuntimeError("inner")
        async with immediate_transaction(chat_db):
            await say(chat_db, "kept")
            after_commit(chat_db, lambda: told.append("once"), key="same")
            after_commit(chat_db, lambda: told.append("twice"), key="same")
            after_commit(chat_db, MagicMock(side_effect=RuntimeError("listener failed")))
            after_commit(chat_db, lambda: told.append("last"))
        assert told == []
    assert told == ["outer", "once", "last"]
    with pytest.raises(RuntimeError, match="outer"):
        async with immediate_transaction(chat_db):
            await say(chat_db, "gone")
            after_commit(chat_db, lambda: told.append("gone"))
            raise RuntimeError("outer")
    async with immediate_transaction(chat_db):
        await say(chat_db, "next")
    assert await said(chat_db) == ["kept", "next"] and told == ["outer", "once", "last"]


@pytest.mark.parametrize("moment", ["before start", "while locked", "inside"])
async def test_cancelled_delete_leaves_the_message_and_frees_the_database(chat_db, monkeypatch, moment):
    message = await say(chat_db)
    reached, execute = asyncio.Event(), chat_db.execute

    async def busy(sql, *args, **kwargs):
        if str(sql).strip().upper().startswith("BEGIN IMMEDIATE") and moment == "while locked":
            reached.set()
            await asyncio.sleep(0)
            raise sqlite3.OperationalError("database is locked")
        return await execute(sql, *args, **kwargs)

    async def delete():
        async with immediate_transaction(chat_db):
            await crud.delete_message(chat_db, message.id)
            reached.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(chat_db, "execute", busy)
    task = asyncio.create_task(delete())
    await (asyncio.sleep(0) if moment == "before start" else reached.wait())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(chat_db, "execute", execute)
    assert await said(chat_db) == ["line"]
    await crud.delete_message(chat_db, message.id)
    assert await said(chat_db) == []


@pytest.mark.parametrize("outcome", ["cancelled before write", "cancelled after write", "failed"])
async def test_interrupted_commit_is_either_saved_and_announced_once_or_undone(chat_db, monkeypatch, outcome):
    told, entered, release, commit = [], asyncio.Event(), asyncio.Event(), chat_db.commit

    async def slow_commit():
        if outcome == "failed":
            raise sqlite3.OperationalError("disk full")
        if outcome == "cancelled after write":
            await commit()
        entered.set()
        await release.wait()
        if outcome == "cancelled before write":
            await commit()

    async def write():
        async with immediate_transaction(chat_db):
            await chat_db.execute("INSERT INTO sessions (id, title) VALUES ('s_new', 'x')")
            after_commit(chat_db, lambda: told.append("saved"))

    monkeypatch.setattr(chat_db, "commit", slow_commit)
    task = asyncio.create_task(write())
    if outcome != "failed":
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        release.set()
    with pytest.raises(sqlite3.OperationalError if outcome == "failed" else asyncio.CancelledError):
        await task
    saved = await scalar(chat_db, "SELECT COUNT(*) FROM sessions WHERE id = 's_new'")
    assert (saved, told) == ((0, []) if outcome == "failed" else (1, ["saved"]))
