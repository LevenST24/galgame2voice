"""Nested immediate_transaction() savepoints, its per-connection lock, and after-commit notifications.

Nested calls run in the same task through SQL savepoints, so the per-connection lock must be
reentrant; a plain asyncio.Lock would deadlock the task against itself.
"""

import asyncio
import sqlite3

import pytest

from galgame2voice.database import crud
from galgame2voice.database.commit_hooks import after_commit
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, immediate_transaction, init_db


@pytest.fixture
async def db_path(tmp_path):
    path = str(tmp_path / "tx.db")
    await init_db(path)
    return path


async def _seed_messages(conn, session_id, *contents):
    await crud.get_or_create_session(conn, session_id)
    return [await crud.add_message(conn, MessageCreate(session_id=session_id, role="user", content_chinese=content))
            for content in contents]


def _assert_released(conn):
    assert getattr(conn, "_imm_tx_depth", 0) == 0
    assert getattr(conn, "_imm_tx_lock_owner", None) is None


async def insert(conn, name="Test"):
    return await crud.create_voice_profile(conn, VoiceProfileCreate(name=name, gpt_weights_path="", sovits_weights_path=""))


async def test_delete_message_outer_rollback_preserves_message(db_path):
    async with get_db(db_path) as conn:
        (msg,) = await _seed_messages(conn, "sess_rollback", "待保护消息")
        with pytest.raises(RuntimeError, match="Simulated crash"):
            async with immediate_transaction(conn):
                await crud.delete_message(conn, msg.id)
                raise RuntimeError("Simulated crash during transaction")
        assert await crud.count_session_messages(conn, "sess_rollback") == 1
        assert [m.id for m in await crud.get_recent_messages(conn, "sess_rollback", limit=10)] == [msg.id]


async def test_concurrent_burst_deleting_same_message(db_path):
    async with get_db(db_path) as conn:
        (msg,) = await _seed_messages(conn, "race_session", "race_target")

    async def worker():
        async with get_db(db_path) as c:
            await crud.delete_message(c, msg.id)

    await asyncio.gather(*(worker() for _ in range(20)))
    async with get_db(db_path) as conn:
        assert await crud.count_session_messages(conn, "race_session") == 0


async def test_deeply_nested_savepoints_and_partial_rollback(db_path):
    """An inner failure restores only the inner deletes. The outer delete stays committed."""
    async with get_db(db_path) as conn:
        created_ids = [m.id for m in await _seed_messages(conn, "sess_nest", *(f"nest_msg_{i}" for i in range(8)))]

        async def recursive_step(level):
            if level == 8:
                await crud.delete_message(conn, created_ids[0])
                await crud.delete_message(conn, created_ids[1])
                raise RuntimeError("Innermost failure trigger")
            async with immediate_transaction(conn):
                assert getattr(conn, "_imm_tx_depth", 0) == level + 1
                await recursive_step(level + 1)

        async with immediate_transaction(conn):
            await crud.delete_message(conn, created_ids[7])
            with pytest.raises(RuntimeError):
                await recursive_step(1)
        assert getattr(conn, "_imm_tx_depth", 0) == 0
        remaining_ids = {m.id for m in await crud.get_recent_messages(conn, "sess_nest", limit=20)}
    assert remaining_ids == set(created_ids) - {created_ids[7]}


async def test_concurrent_connections_burst_load(db_path):
    """Twenty workers each keep the odd messages. Integrity stays ok and 80 rows remain."""
    async def worker_burst(worker_idx):
        async with get_db(db_path) as c:
            for i in range(8):
                msg = await crud.add_message(c, MessageCreate(session_id="sess_burst", role="user", content_chinese=f"w{worker_idx}_m{i}"))
                if i % 2 == 0:
                    await crud.delete_message(c, msg.id)

    await asyncio.gather(*(worker_burst(i) for i in range(20)))
    async with get_db(db_path) as conn:
        assert await crud.count_session_messages(conn, "sess_burst") == 80
        assert (await (await conn.execute("PRAGMA integrity_check;")).fetchone())[0] == "ok"


async def _cancel_task(coro, started=None):
    task = asyncio.create_task(coro)
    if started is None:
        await asyncio.sleep(0)
    else:
        await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_task_cancellation_during_delete_message(db_path):
    """Cancellation during begin, lock retry, and the body restores depth and the row."""
    async with get_db(db_path) as conn:
        (msg,) = await _seed_messages(conn, "sess_cancel", "cancel_me")

        async def delete_then_wait(entered=None):
            async with immediate_transaction(conn):
                await crud.delete_message(conn, msg.id)
                if entered is not None:
                    entered.set()
                await asyncio.sleep(5)

        await _cancel_task(delete_then_wait())
        _assert_released(conn)
        assert await crud.count_session_messages(conn, "sess_cancel") == 1

        orig_execute = conn.execute
        begin_started = asyncio.Event()

        async def failing_begin_execute(sql, *args, **kwargs):
            if str(sql).strip().upper().startswith("BEGIN IMMEDIATE"):
                begin_started.set()
                await asyncio.sleep(0.05)
                raise sqlite3.OperationalError("database is locked")
            return await orig_execute(sql, *args, **kwargs)

        conn.execute = failing_begin_execute
        try:
            await _cancel_task(delete_then_wait(), begin_started)
        finally:
            conn.execute = orig_execute
        _assert_released(conn)

        entered_body = asyncio.Event()
        await _cancel_task(delete_then_wait(entered_body), entered_body)
        _assert_released(conn)
        assert await crud.count_session_messages(conn, "sess_cancel") == 1
        await crud.delete_message(conn, msg.id)
        assert await crud.count_session_messages(conn, "sess_cancel") == 0


async def test_immediate_transaction_nested_in_active_transaction(db_path):
    """Entering immediate_transaction inside a deferred transaction must not fail with 'cannot start transaction'."""
    async with get_db(db_path) as conn:
        await conn.execute("INSERT INTO settings (id, active_provider_id) VALUES (1, 'deepseek') "
                           "ON CONFLICT(id) DO UPDATE SET active_provider_id='deepseek';")
        assert conn.in_transaction or getattr(getattr(conn, "_conn", None), "in_transaction", False)
        async with immediate_transaction(conn):
            await conn.execute("UPDATE settings SET active_provider_id='openai' WHERE id=1;")
    async with get_db(db_path) as conn:
        assert (await (await conn.execute("SELECT active_provider_id FROM settings WHERE id=1;")).fetchone())[0] == "openai"


async def test_savepoint_rollback_discards_only_its_notifications(db_path):
    notifications = []
    async with get_db(db_path) as conn:
        async with immediate_transaction(conn):
            after_commit(conn, lambda: notifications.append("outer"))
            with pytest.raises(RuntimeError):
                async with immediate_transaction(conn):
                    await insert(conn, "Rolled back")
                    after_commit(conn, lambda: notifications.append("inner"))
                    raise RuntimeError("rollback inner")
            async with immediate_transaction(conn):
                await insert(conn, "Committed")
                after_commit(conn, lambda: notifications.append("once"), key="same")
                after_commit(conn, lambda: notifications.append("duplicate"), key="same")
            assert notifications == []
        assert notifications == ["outer", "once"]
        assert [profile.name for profile in await crud.list_voice_profiles(conn)] == ["Committed"]


async def test_outer_rollback_does_not_leak_callbacks_into_next_transaction(db_path):
    notifications = []
    async with get_db(db_path) as conn:
        with pytest.raises(RuntimeError):
            async with immediate_transaction(conn):
                await insert(conn)
                after_commit(conn, lambda: notifications.append("rolled back"))
                raise RuntimeError("outer rollback")
        async with immediate_transaction(conn):
            await insert(conn, "Next")
            after_commit(conn, lambda: notifications.append("next"))
    assert notifications == ["next"]


@pytest.mark.parametrize("after_write", [False, True])
async def test_cancelled_commit_settles_then_notifies_once(db_path, monkeypatch, after_write):
    entered, release = asyncio.Event(), asyncio.Event()
    notifications = []
    async with get_db(db_path) as conn:
        commit = conn.commit

        async def controlled_commit():
            if after_write:
                await commit()
            entered.set()
            await release.wait()
            if not after_write:
                await commit()

        monkeypatch.setattr(conn, "commit", controlled_commit)

        async def write():
            async with immediate_transaction(conn):
                await insert(conn)
                after_commit(conn, lambda: notifications.append("committed"))

        task = asyncio.create_task(write())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert notifications == ["committed"]
    async with get_db(db_path) as reader:
        assert len(await crud.list_voice_profiles(reader)) == 1


async def test_commit_failure_rolls_back_without_notification(db_path, monkeypatch):
    notifications = []
    async with get_db(db_path) as conn:
        async def failed_commit():
            raise sqlite3.OperationalError("synthetic commit failure")

        monkeypatch.setattr(conn, "commit", failed_commit)
        with pytest.raises(sqlite3.OperationalError, match="synthetic"):
            async with immediate_transaction(conn):
                await insert(conn)
                after_commit(conn, lambda: notifications.append("wrong"))
        assert notifications == []
        assert await crud.list_voice_profiles(conn) == []


async def test_notification_failure_cannot_undo_commit_or_skip_other_callbacks(db_path):
    notifications = []

    def broken():
        raise RuntimeError("synthetic notification failure")

    async with get_db(db_path) as conn:
        async with immediate_transaction(conn):
            await insert(conn)
            after_commit(conn, broken)
            after_commit(conn, lambda: notifications.append("next"))
        assert len(await crud.list_voice_profiles(conn)) == 1
    assert notifications == ["next"]


async def test_notifications_require_the_transaction_owner(db_path):
    async with get_db(db_path) as conn:
        with pytest.raises(RuntimeError, match="current task"):
            after_commit(conn, lambda: None)
        async with immediate_transaction(conn):
            async def other_task():
                after_commit(conn, lambda: None)
            with pytest.raises(RuntimeError, match="current task"):
                await asyncio.create_task(other_task())
