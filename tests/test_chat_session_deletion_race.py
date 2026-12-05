"""A deleted or cleared conversation must not be recreated by an in-flight reply."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_service import ChatService


@asynccontextmanager
async def _paused_after_first_text(tmp_path, partial_text, prompt, session_id):
    """Start a stream, check turn_started and the first text, and hold the reply until release is set."""
    database = tmp_path / "chat.db"
    await init_db(database)
    release = asyncio.Event()

    async def tokens(*args, **kwargs):
        yield partial_text
        await release.wait()
        yield ' answer","japanese":""}'

    service = ChatService(db_path=database)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=tokens, api_key="synthetic"), "test", "custom"))
    service._extract_memory_safe = AsyncMock()
    stream = service.stream_chat(prompt, session_id=session_id)
    try:
        started = await asyncio.wait_for(stream.__anext__(), 5)
        assert started["event"] == "turn_started"
        assert started["data"]["session_id"] == session_id
        assert isinstance(started["data"]["user_message_id"], int) and started["data"]["user_message_id"] > 0
        assert (await asyncio.wait_for(stream.__anext__(), 5))["event"] == "text"
        yield database, release, stream
    finally:
        release.set()
        await stream.aclose()
        await service.aclose()


async def _remove(database, session_id, change):
    async with get_db(database) as conn:
        if change == "clear":
            assert await crud.clear_session_messages(conn, session_id)
        else:
            assert await crud.delete_session(conn, session_id)
            if change == "recreate":
                await crud.add_message(conn, MessageCreate(session_id=session_id, role="user", content_chinese="New conversation"))


async def _rows(database, session_id):
    async with get_db(database) as conn:
        sessions = await (await conn.execute("SELECT id FROM sessions WHERE id = ?", (session_id,))).fetchall()
        rows = await (await conn.execute(
            "SELECT role, content_chinese FROM messages WHERE session_id = ? ORDER BY id", (session_id,))).fetchall()
    return bool(sessions), [(row[0], row[1]) for row in rows]


@pytest.mark.parametrize("finish", [False, True])
@pytest.mark.parametrize("recreate", [False, True])
async def test_deleted_session_is_not_resurrected_by_stream(tmp_path, finish, recreate):
    async with _paused_after_first_text(tmp_path, '{"chinese":"Synthetic partial', "Original question", "deleted") as (
            database, release, stream):
        await _remove(database, "deleted", "recreate" if recreate else "delete")
        if finish:
            release.set()
            assert not any(event["event"] == "done" for event in [event async for event in stream])
        else:
            await stream.aclose()
        assert await _rows(database, "deleted") == (recreate, [("user", "New conversation")] if recreate else [])


@pytest.mark.parametrize("change", ["clear", "delete", "recreate"])
async def test_removed_stream_turn_reports_error(tmp_path, change):
    async with _paused_after_first_text(tmp_path, '{"chinese":"Partial', "Question", "s") as (database, release, stream):
        await _remove(database, "s", change)
        release.set()
        events = [event async for event in stream]
        errors = [event["data"] for event in events if event["event"] == "error"]
        assert errors == [{"error": "对话已被删除或清空，本次回复未保存。", "error_code": "turn_unavailable"}]
        assert not any(event["event"] == "done" for event in events)
        assert (await _rows(database, "s"))[1] == ([("user", "New conversation")] if change == "recreate" else [])
