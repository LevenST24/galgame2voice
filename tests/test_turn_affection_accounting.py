"""A chat turn earns affection only when its reply is saved.

An empty or unsaved reply withdraws the user's message so it can be sent
again; awarding points for it as well would count the same message twice.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from galgame2voice.adapters.base import LLMResponse
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils.error_diagnostics import EmptyReplyError, StreamTruncatedError, chat_error_payload

# Base turn (+1) plus a compliment (+2) when the turn counts.
PROMPT = "你今天真可爱"
EMPTY_REPLY = json.dumps({"chinese": "", "japanese": ""})
# No Japanese line, so the turn needs no voice engine.
TEXT_REPLY = json.dumps({"chinese": "嗯，谢谢你～", "japanese": ""}, ensure_ascii=False)
# Two voiced lines: the text is final long before local GPT-SoVITS finishes them.
VOICED_REPLY = json.dumps({"tts": {"emotion": "happy"}, "lines": [
    {"zh": "谢谢你～", "ja": "ありがとう～", "emotion": "happy", "act": {}},
    {"zh": "我好开心。", "ja": "嬉しいです。", "emotion": "happy", "act": {}},
]}, ensure_ascii=False)


def _service(database, reply: str) -> ChatService:
    async def stream_chat(*args, **kwargs):
        yield reply

    async def chat(*args, **kwargs):
        return LLMResponse(content=reply)

    service = ChatService(db_path=database)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=stream_chat, chat=chat, api_key="synthetic"), "test", "custom",
    ))
    service._extract_memory_safe = AsyncMock()
    return service


def _voiced_service(database, tmp_path, *, truncated: bool = False) -> ChatService:
    """The reply text arrives at once; its voice never finishes on its own."""
    async def stream_chat(*args, **kwargs):
        if truncated:
            yield VOICED_REPLY[: VOICED_REPLY.index("我好开心")]
            raise StreamTruncatedError()
        yield VOICED_REPLY

    async def synthesize(sentence, **kwargs):
        if truncated:
            # Complete lines before a max-length cut finish voicing before the held error ends the turn.
            path = tmp_path / f"{kwargs['filename_prefix']}.wav"
            path.write_bytes(b"RIFF")
            return f"/audio/{path.name}", path, {}
        await asyncio.Event().wait()  # local GPT-SoVITS is still making this line

    tts = SimpleNamespace(audio_dir=tmp_path, db_path=str(database),
                          synthesize_to_file=AsyncMock(side_effect=synthesize))
    service = ChatService(db_path=database, tts_service=tts,
                          metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})))
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=stream_chat, chat=chat_stub, api_key="synthetic"), "test", "custom",
    ))
    service._extract_memory_safe = AsyncMock()
    settle = service.affection_service.handle_turn_affection
    service.affection_service.handle_turn_affection = AsyncMock(side_effect=settle)
    return service


async def chat_stub(*args, **kwargs):
    return LLMResponse(content=VOICED_REPLY)


async def _state(database):
    async with get_db(database) as conn:
        points = await (await conn.execute(
            "SELECT COALESCE(SUM(affection_score), 0), COALESCE(SUM(daily_points_earned), 0)"
            " FROM character_affection"
        )).fetchone()
        roles = [row[0] for row in await (await conn.execute("SELECT role FROM messages ORDER BY id")).fetchall()]
    return tuple(points), roles


async def _stream_turn(service: ChatService) -> list[dict]:
    events = [event async for event in service.stream_chat(PROMPT, session_id="affection")]
    await service.aclose()
    return events


@pytest.mark.asyncio
async def test_streamed_reply_earns_affection(tmp_path):
    database = tmp_path / "chat.db"
    await init_db(database)
    await _stream_turn(_service(database, TEXT_REPLY))
    assert await _state(database) == ((3, 3), ["user", "assistant"])


@pytest.mark.asyncio
async def test_streamed_empty_reply_earns_no_affection(tmp_path):
    database = tmp_path / "chat.db"
    await init_db(database)
    service = _service(database, EMPTY_REPLY)
    service.affection_service.handle_turn_affection = AsyncMock()
    events = await _stream_turn(service)
    assert len(events) == 2
    assert events[0].get("event") == "turn_started"
    assert events[0].get("data", {}).get("session_id") == "affection"
    user_msg_id = events[0].get("data", {}).get("user_message_id")
    assert isinstance(user_msg_id, int) and user_msg_id > 0
    assert events[1:] == [{"event": "error", "data": chat_error_payload(EmptyReplyError())}]
    service.affection_service.handle_turn_affection.assert_not_awaited()
    assert await _state(database) == ((0, 0), [])


@pytest.mark.asyncio
async def test_another_characters_turn_skips_natsume_keywords(tmp_path):
    database = tmp_path / "chat.db"
    await init_db(database)
    async with get_db(database) as conn:
        await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="千早爱音", gpt_weights_path="", sovits_weights_path="",
        ))
    service = _service(database, TEXT_REPLY)
    # 「兼职」 earns +3 only with 四季夏目; any other character gets the base point.
    _ = [e async for e in service.stream_chat("今天去兼职了", session_id="other", character_name="千早爱音")]
    await service.aclose()
    assert (await _state(database))[0] == (1, 1)


async def _replies(database):
    async with get_db(database) as conn:
        rows = await (await conn.execute(
            "SELECT content_chinese FROM messages WHERE role = 'assistant' ORDER BY id")).fetchall()
    return [row[0] for row in rows]


@pytest.mark.asyncio
async def test_reply_stopped_while_voicing_earns_affection(tmp_path):
    database = tmp_path / "chat.db"
    await init_db(database)
    service = _voiced_service(database, tmp_path)
    cancel = asyncio.Event()
    async for event in service.stream_chat(PROMPT, session_id="affection", cancel_event=cancel):
        if event.get("event") == "progress" and event.get("data", {}).get("stage") == "voice":
            cancel.set()  # 停止, switching chats, going home or reloading
    await service.aclose()
    assert await _replies(database) == ["谢谢你～我好开心。"]
    assert await _state(database) == ((3, 3), ["user", "assistant"])
    service.affection_service.handle_turn_affection.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnect_while_voicing_earns_affection_once(tmp_path):
    database = tmp_path / "chat.db"
    await init_db(database)
    service = _voiced_service(database, tmp_path)
    stream = service.stream_chat(PROMPT, session_id="affection")
    async for event in stream:
        if event.get("event") == "progress" and event.get("data", {}).get("stage") == "voice":
            break
    await stream.aclose()  # the browser went away mid-voice
    await service.aclose()
    assert await _replies(database) == ["谢谢你～我好开心。"]
    assert await _state(database) == ((3, 3), ["user", "assistant"])
    service.affection_service.handle_turn_affection.assert_awaited_once()


@pytest.mark.asyncio
async def test_reply_cut_short_by_provider_earns_no_affection(tmp_path):
    database = tmp_path / "chat.db"
    await init_db(database)
    service = _voiced_service(database, tmp_path, truncated=True)
    events = [event async for event in service.stream_chat(PROMPT, session_id="affection")]
    await service.aclose()
    assert any(event.get("event") == "error" for event in events)
    assert await _replies(database) == ["谢谢你～"]
    assert await _state(database) == ((0, 0), ["user", "assistant"])
    service.affection_service.handle_turn_affection.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_during_stopped_reply_commit_still_settles_affection_once(tmp_path, monkeypatch):
    """A disconnect cancelling the task right after the stopped reply commits still settles affection in teardown."""
    database = tmp_path / "chat.db"
    await init_db(database)
    service = _voiced_service(database, tmp_path)
    cancel = asyncio.Event()
    real_add, real_commit = crud.add_message, aiosqlite.Connection.commit
    assistant_pending = False
    cancelled_after_commit = asyncio.Event()
    consumer = None

    async def add_and_arm(conn, message):
        nonlocal assistant_pending
        result = await real_add(conn, message)
        if message.role == "assistant":
            assistant_pending = True
        return result

    async def commit_and_cancel(conn):
        nonlocal assistant_pending
        await real_commit(conn)
        if assistant_pending:
            assistant_pending = False
            cancelled_after_commit.set()
            consumer.cancel()

    monkeypatch.setattr(crud, "add_message", add_and_arm)
    monkeypatch.setattr(aiosqlite.Connection, "commit", commit_and_cancel)

    async def consume():
        async for event in service.stream_chat(PROMPT, session_id="affection", cancel_event=cancel):
            if event.get("event") == "progress" and event.get("data", {}).get("stage") == "voice":
                cancel.set()

    consumer = asyncio.create_task(consume())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=10)
    await service.aclose()
    assert cancelled_after_commit.is_set()
    assert await _replies(database) == ["谢谢你～我好开心。"]
    assert await _state(database) == ((3, 3), ["user", "assistant"])
    service.affection_service.handle_turn_affection.assert_awaited_once()
