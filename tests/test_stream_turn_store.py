"""TurnReplyStore: one streamed turn's reply is saved once, and marked saved only after its commit."""

import asyncio
import sqlite3

import aiosqlite
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.stream_turn_store import TurnReplyStore
from galgame2voice.services.chat_pipelines.turn_persistence import TurnUnavailableError


async def _rows(database, columns="role, content_chinese"):
    async with get_db(database) as conn:
        rows = await (await conn.execute(
            f"SELECT {columns} FROM messages WHERE session_id='test' ORDER BY id",
        )).fetchall()
    return [tuple(row) for row in rows]


async def _store_with_question(tmp_path, name, **kwargs):
    database = tmp_path / name
    await init_db(database)
    async with get_db(database) as conn:
        user = await crud.add_message(conn, MessageCreate(session_id="test", role="user", content_chinese="Question"))
    store = TurnReplyStore(db_path=database, session_id="test", user_message_id=user.id, **kwargs)
    return database, user, store


async def _delete_user_message(database, user):
    async with get_db(database) as conn:
        await crud.delete_message(conn, user.id)


async def test_full_reply_is_saved_against_its_question_and_runs_the_kept_hook_once(tmp_path):
    kept = []
    database, user, store = await _store_with_question(tmp_path, "full.db", on_turn_kept=lambda: kept.append(1))

    await store.save_full(
        content_chinese="Answer", content_japanese="答え", lines=[{"zh": "Answer", "ja": "答え"}],
        audio_url="/audio/full.wav", latency_ms=12,
    )

    rows = await _rows(database, "id, role, content_chinese, audio_url, reply_to_message_id")
    assert [row[1:] for row in rows] == [
        ("user", "Question", "", None), ("assistant", "Answer", "/audio/full.wav", user.id),
    ]
    assert store.saved and store.message_id == rows[-1][0]
    assert kept == [1]


async def test_partial_reply_is_saved_without_audio_and_runs_on_committed(tmp_path):
    committed = []
    database, _, store = await _store_with_question(tmp_path, "partial.db")

    await store.save_partial(
        content_chinese="Half", content_japanese="", lines=None, latency_ms=3,
        on_committed=lambda: committed.append(store.saved),
    )

    assert await _rows(database, "role, content_chinese, audio_url") == [
        ("user", "Question", ""), ("assistant", "Half", ""),
    ]
    assert committed == [True]


async def test_kept_hook_failure_does_not_undo_the_saved_reply(tmp_path):
    def broken_hook():
        raise RuntimeError("synthetic hook failure")

    database, _, store = await _store_with_question(tmp_path, "hook.db", on_turn_kept=broken_hook)

    await store.save_partial(content_chinese="Half", content_japanese="", lines=None, latency_ms=0)

    assert store.saved
    assert await _rows(database, "role") == [("user",), ("assistant",)]


async def test_removed_question_stops_a_full_save_but_not_a_partial_one(tmp_path):
    kept = []
    database, user, store = await _store_with_question(tmp_path, "removed.db", on_turn_kept=lambda: kept.append(1))
    await _delete_user_message(database, user)

    with pytest.raises(TurnUnavailableError):
        await store.save_full(content_chinese="Answer", content_japanese="", lines=None, audio_url="", latency_ms=0)
    await store.save_partial(content_chinese="Half", content_japanese="", lines=None, latency_ms=0)

    assert await _rows(database) == []
    assert not store.saved and store.message_id is None
    assert kept == []


async def test_withdraw_deletes_only_the_turns_question(tmp_path):
    database, _, store = await _store_with_question(tmp_path, "withdraw.db")
    async with get_db(database) as conn:
        await crud.add_message(conn, MessageCreate(session_id="test", role="user", content_chinese="Earlier"))

    await store.withdraw_user_message()

    assert await _rows(database) == [("user", "Earlier")]
    assert not store.saved


@pytest.mark.parametrize("partial", [False, True])
async def test_failed_assistant_commit_does_not_mark_reply_as_saved(tmp_path, monkeypatch, partial):
    database, _, store = await _store_with_question(tmp_path, "commit-failure.db")

    async def fail_commit(conn):
        raise sqlite3.OperationalError("synthetic commit failure")

    monkeypatch.setattr(aiosqlite.Connection, "commit", fail_commit)
    if partial:
        await store.save_partial(content_chinese="Answer", content_japanese="", lines=None, latency_ms=0)
    else:
        with pytest.raises(sqlite3.OperationalError, match="synthetic commit failure"):
            await store.save_full(
                content_chinese="Answer", content_japanese="", lines=None, audio_url="/audio/test.wav", latency_ms=1,
            )
    monkeypatch.undo()
    assert not store.saved
    assert store.message_id is None
    assert await _rows(database, "role") == [("user",)]


async def test_partial_reply_commit_followed_by_cancellation_marks_its_real_id(tmp_path, monkeypatch):
    database, _, store = await _store_with_question(tmp_path, "partial-cancel.db")
    real_commit = aiosqlite.Connection.commit
    operation = None

    async def commit_then_cancel(conn):
        await real_commit(conn)
        operation.cancel()

    monkeypatch.setattr(aiosqlite.Connection, "commit", commit_then_cancel)
    operation = asyncio.create_task(
        store.save_partial(content_chinese="Partial answer", content_japanese="", lines=None, latency_ms=0),
    )
    with pytest.raises(asyncio.CancelledError):
        await operation
    monkeypatch.undo()
    async with get_db(database) as conn:
        row = await (await conn.execute("SELECT id FROM messages WHERE role='assistant'")).fetchone()
    assert store.saved
    assert row is not None and store.message_id == row[0]
