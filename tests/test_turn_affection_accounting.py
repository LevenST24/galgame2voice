"""A chat turn earns affection and teaches memory only when its reply is saved.

An empty or unsaved reply withdraws the user's message so it can be sent
again; counting it as well would count the same message twice.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from galgame2voice.adapters.base import LLMResponse
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils.error_diagnostics import EmptyReplyError, chat_error_payload

# Base turn (+1) plus a compliment (+2) when the turn counts.
PROMPT = "你今天真可爱"
EMPTY_REPLY = json.dumps({"chinese": "", "japanese": ""})
# No Japanese line, so the turn needs no voice engine.
TEXT_REPLY = json.dumps({"chinese": "嗯，谢谢你～", "japanese": ""}, ensure_ascii=False)


async def _service(tmp_path, reply, *, delay=0.0, extract_memory=False):
    database = tmp_path / "chat.db"
    await init_db(database)

    async def stream_chat(*args, **kwargs):
        # Give background work started with the turn time to finish first.
        await asyncio.sleep(delay)
        yield reply

    async def chat(*args, **kwargs):
        return LLMResponse(content=reply)

    service = ChatService(db_path=database)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=stream_chat, chat=chat, api_key="synthetic"), "test", "custom"))
    if not extract_memory:
        service._extract_memory_safe = AsyncMock()
    return database, service


async def _rows(database, sql):
    async with get_db(database) as conn:
        return [tuple(row) for row in await (await conn.execute(sql)).fetchall()]


async def _state(database):
    [points] = await _rows(database, "SELECT COALESCE(SUM(affection_score), 0), COALESCE(SUM(daily_points_earned), 0)"
                                     " FROM character_affection")
    return points, [row[0] for row in await _rows(database, "SELECT role FROM messages ORDER BY id")]


async def _turn(service, prompt=PROMPT, session_id="affection", **kwargs):
    events = [event async for event in service.stream_chat(prompt, session_id=session_id, **kwargs)]
    await service.aclose()
    return events


async def test_streamed_reply_earns_affection(tmp_path):
    database, service = await _service(tmp_path, TEXT_REPLY)
    await _turn(service)
    assert await _state(database) == ((3, 3), ["user", "assistant"])


async def test_streamed_empty_reply_earns_no_affection(tmp_path):
    database, service = await _service(tmp_path, EMPTY_REPLY)
    service.affection_service.handle_turn_affection = AsyncMock()
    events = await _turn(service)
    assert len(events) == 2
    assert events[0].get("event") == "turn_started"
    assert events[0].get("data", {}).get("session_id") == "affection"
    user_msg_id = events[0].get("data", {}).get("user_message_id")
    assert isinstance(user_msg_id, int) and user_msg_id > 0
    assert events[1:] == [{"event": "error", "data": chat_error_payload(EmptyReplyError())}]
    service.affection_service.handle_turn_affection.assert_not_awaited()
    assert await _state(database) == ((0, 0), [])


async def test_another_characters_turn_skips_natsume_keywords(tmp_path):
    database, service = await _service(tmp_path, TEXT_REPLY)
    async with get_db(database) as conn:
        await crud.create_voice_profile(conn, VoiceProfileCreate(name="千早爱音", gpt_weights_path="", sovits_weights_path=""))
    # 「兼职」 earns +3 only with 四季夏目; any other character gets the base point.
    await _turn(service, "今天去兼职了", "other", character_name="千早爱音")
    assert (await _state(database))[0] == (1, 1)


async def _memory_turn(tmp_path, reply):
    database, service = await _service(tmp_path, reply, delay=0.2, extract_memory=True)
    events = await _turn(service, "我叫小明", "memory")
    roles = [row[0] for row in await _rows(database, "SELECT role FROM messages ORDER BY id")]
    facts = await _rows(database, "SELECT fact_key, fact_value FROM user_memories")
    nicks = [row[0] for row in await _rows(database, "SELECT custom_nickname FROM character_affection")]
    return events, roles, facts, nicks


async def test_withdrawn_prompt_teaches_no_memory(tmp_path):
    events, roles, facts, nicks = await _memory_turn(tmp_path, EMPTY_REPLY)
    assert events[-1]["event"] == "error"
    assert (roles, facts) == ([], [])
    assert all(n is None for n in nicks)


async def test_kept_turn_still_teaches_memory(tmp_path):
    events, roles, facts, _ = await _memory_turn(tmp_path, json.dumps({"chinese": "嗯，好的。", "japanese": ""}, ensure_ascii=False))
    assert events[-1]["event"] == "done"
    assert roles == ["user", "assistant"]
    assert ("player_name", "小明") in facts
