"""The player's database: snapshots, recovery, damaged files, upgrades and interrupted writes."""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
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
from galgame2voice.utils import path_guard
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


def test_two_snapshots_within_one_tick_of_a_coarse_clock_are_both_kept(database, monkeypatch):
    tick = datetime(2026, 10, 22, 4, 25, 22, 880826)
    readings = iter([tick] * 4 + [tick + timedelta(milliseconds=2)] * 4)
    monkeypatch.setattr(backups, "datetime", type("Clock", (datetime,), {"now": lambda *_: next(readings)}))
    first, second = (backups.create_database_backup(database, required=True) for _ in range(2))
    assert backups.list_database_backups(database) == [second, first] and first != second


def test_one_snapshot_a_day_plus_upgrade_snapshots_and_only_five_are_kept(tmp_path, database):
    originals = tmp_path / "backups" / "before_restore_original"
    originals.mkdir(parents=True)
    (originals / "chat.db").write_bytes(b"preserved original")
    first = backups.ensure_daily_database_backup(database)
    assert datetime.now().strftime("%Y%m%d") in first.name
    assert backups.ensure_daily_database_backup(database) is None
    assert backups.create_database_backup(database) is None
    first.write_bytes(b"cut off")  # a damaged snapshot does not count as today's
    assert backups.create_database_backup(database)
    snapshots = [backups.create_database_backup(database, required=True) for _ in range(7)]
    assert backups.list_database_backups(database) == snapshots[:-6:-1]
    for snapshot in snapshots[-5:]:  # taken while the computer's clock was wrong
        snapshot.rename(snapshot.with_name(f"{database.name}.bak_2099{snapshot.name[-18:]}"))
    assert backups.create_database_backup(database, required=True).exists()
    with database.open("r+b") as file:  # one damaged page of the newest messages
        file.seek(-4096, os.SEEK_END)
        file.write(b"\xff" * 4096)
    with pytest.raises(RuntimeError, match="原数据库"):
        backups.create_database_backup(database, required=True)
    assert len(backups.list_database_backups(database)) == 5
    assert (originals / "chat.db").read_bytes() == b"preserved original"
    for empty in (tmp_path / "missing.db", tmp_path / "empty.db"):
        assert backups.create_database_backup(empty) is None
        empty.write_bytes(b"")
        assert backups.create_database_backup(empty) is None


async def test_failed_snapshot_keeps_the_older_ones_and_stops_an_upgrade(tmp_path, monkeypatch):
    database = small_database(tmp_path / "chat.db", version=1)
    original = backups.create_database_backup(database, required=True)
    original = original.rename(original.with_name(f"{database.name}.bak_old"))

    def denied(_source, destination):
        destination.write_bytes(b"incomplete")
        raise PermissionError("write denied")

    monkeypatch.setattr(backups, "_snapshot", denied)
    assert backups.create_database_backup(database) is None
    with pytest.raises(RuntimeError, match="停止升级"):
        await init_db(database)
    assert read(database, "PRAGMA user_version") == [(1,)]
    assert backups.list_database_backups(database) == [original]
    assert not list(original.parent.glob(".pending_*"))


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
    start = AsyncMock(side_effect=[sqlite3.OperationalError("database is locked"), None, sqlite3.IntegrityError("x")])
    monkeypatch.setattr(crud, "init_schema_and_seeds", start)
    await init_db(tmp_path / "new.db")  # tries again
    with pytest.raises(sqlite3.IntegrityError):
        await init_db(tmp_path / "new.db")


async def test_newer_database_is_not_modified_by_an_older_app(tmp_path):
    path = small_database(tmp_path / "chat.db", version=CURRENT_SCHEMA_VERSION + 1)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="较新的版本"):
        await init_db(path)
    assert path.read_bytes() == before


@pytest.fixture
def recovery(database):
    selected = backups.create_database_backup(database, required=True)
    originals = {database: b"damaged database", Path(f"{database}-wal"): b"original wal"}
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


ADDED_AFTER_VERSION_2 = """messages.lines_json messages.reply_to_message_id messages.picture providers.reasoning_effort
    voice_profiles.package_id user_memories.fulfilled_at sessions.settings_json settings.voice_readings
    settings.voice_keep_days settings.stt_engine settings.inference_precision settings.allow_private_llm_endpoints
    settings.telegram_enabled settings.telegram_admin_ids""".split()
COLUMNS = "SELECT t.name, c.name FROM sqlite_master t, pragma_table_info(t.name) c WHERE t.type='table' ORDER BY 1, 2"


async def old_database(path, *, version, cascade=True):
    await init_db(path)
    very_old = """DROP INDEX idx_messages_session_reply_to; DROP INDEX ux_user_memories_key;
        INSERT INTO user_memories (character_id,fact_key,fact_value) VALUES (9,'preference','Older memory');"""
    for column in ADDED_AFTER_VERSION_2:
        very_old += "ALTER TABLE {} DROP COLUMN {};".format(*column.split("."))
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
            {very_old if version < 3 else ""}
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
    await init_db(tmp_path / "new.db")
    assert read(path, COLUMNS) == read(tmp_path / "new.db", COLUMNS)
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
            ("mixed", str(new_root / tails[0]), tails[1], str(external)),
            ("engine", *(str(gone_root / "GPT-SoVITS" / file) for file in ("v.ckpt", "v.pth", "v.wav")))]
    engine = tmp_path / "moved" / "GPT-SoVITS"
    engine.mkdir(parents=True)
    (engine / "v.ckpt").write_bytes(b"x")
    monkeypatch.setattr(path_guard, "discover_gpt_sovits_roots", lambda: [engine])
    async with get_db() as conn:
        await conn.executemany("INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, "
                               "ref_audio_path, prompt_text) VALUES (?, ?, ?, ?, '')", rows)
        await migrations.auto_heal_voice_profiles(conn)
        await conn.commit()
    healed = {row[0]: row[1:] for row in read(
        get_database_path(), "SELECT name, gpt_weights_path, sovits_weights_path, ref_audio_path FROM voice_profiles")}
    assert healed == {"gone": tails, "kept": tails, "mixed": (*tails[:2], str(external)),
                      "engine": (str(engine / "v.ckpt"), *rows[-1][2:])}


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


@pytest.mark.parametrize("moment", ["as it begins", "while locked", "inside"])
async def test_cancelled_delete_leaves_the_message_and_frees_the_database(chat_db, monkeypatch, moment):
    message = await say(chat_db)
    reached, execute = asyncio.Event(), chat_db.execute

    async def busy(sql, *args, **kwargs):
        if sql.startswith("BEGIN IMMEDIATE") and moment == "while locked":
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
    await (asyncio.sleep(0) if moment == "as it begins" else reached.wait())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(chat_db, "execute", execute)
    assert await said(chat_db) == ["line"] and not chat_db.in_transaction
    await crud.delete_message(chat_db, message.id)
    assert await said(chat_db) == []


@pytest.mark.parametrize("failed", [False, True])
async def test_interrupted_commit_is_either_saved_and_announced_once_or_undone(chat_db, monkeypatch, failed):
    told, entered, release, commit = [], asyncio.Event(), asyncio.Event(), chat_db.commit

    async def slow_commit():
        if failed:
            raise sqlite3.OperationalError("disk full")
        entered.set()
        await release.wait()
        await commit()

    async def write():
        async with immediate_transaction(chat_db):
            await chat_db.execute("INSERT INTO sessions (id, title) VALUES ('s_new', 'x')")
            after_commit(chat_db, lambda: told.append("saved"))

    monkeypatch.setattr(chat_db, "commit", slow_commit)
    task = asyncio.create_task(write())
    if not failed:
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        release.set()
    with pytest.raises(sqlite3.OperationalError if failed else asyncio.CancelledError):
        await task
    saved = await scalar(chat_db, "SELECT COUNT(*) FROM sessions WHERE id = 's_new'")
    assert (saved, told) == ((0, []) if failed else (1, ["saved"]))
