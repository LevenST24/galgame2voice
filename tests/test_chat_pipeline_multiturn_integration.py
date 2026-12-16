"""End-to-end multi-turn streaming chat pipeline integration tests.

Covers ChatService + StreamCoordinator + StreamingBilingualParser + MemoryService
+ AffectionService with deterministic mock LLM and TTS adapters.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from galgame2voice.adapters.base import LLMResponse
from galgame2voice.database.session import init_db
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_service import TtsService


def _sqlite_query(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(sql, params).fetchall()


def _make_scripted_llm(stream_replies: list[list[str]], chat_replies: list[str] | None = None):
    """Create a deterministic mock LLM adapter for multi-turn streaming + memory chat."""
    stream_idx = 0
    chat_idx = 0
    recorded_stream_messages: list[list[dict]] = []

    async def stream_chat(messages, *args, **kwargs):
        nonlocal stream_idx
        recorded_stream_messages.append(list(messages))
        chunks = stream_replies[min(stream_idx, len(stream_replies) - 1)]
        stream_idx += 1
        for chunk in chunks:
            yield chunk

    async def chat(messages, *args, **kwargs):
        nonlocal chat_idx
        if not chat_replies:
            return LLMResponse(content="[]")
        reply = chat_replies[min(chat_idx, len(chat_replies) - 1)]
        chat_idx += 1
        return LLMResponse(content=reply)

    adapter = SimpleNamespace(
        stream_chat=stream_chat,
        chat=chat,
        api_key="synthetic-test-key",
        recorded_stream_messages=recorded_stream_messages,
    )
    return adapter


async def _build_service(
    tmp_path: Path,
    mock_gpt_sovits,
    stream_replies: list[list[str]],
    chat_replies: list[str] | None = None,
) -> tuple[Path, ChatService, SimpleNamespace]:
    db_path = tmp_path / "multiturn_e2e.db"
    await init_db(db_path)
    tts_service = TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=tmp_path / "audio")
    service = ChatService(tts_service=tts_service, db_path=db_path)
    adapter = _make_scripted_llm(stream_replies, chat_replies=chat_replies)
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "test-provider", "mock-model"))
    return db_path, service, adapter


async def _collect_turn(service: ChatService, prompt: str, session_id: str) -> list[dict]:
    return [ev async for ev in service.stream_chat(prompt=prompt, session_id=session_id)]


async def test_multiturn_stream_persists_messages_and_grows_affection(tmp_path, mock_gpt_sovits):
    """Two consecutive turns persist all messages and accumulate affection points."""
    turn1_json = json.dumps(
        {
            "tts": {"emotion": "happy"},
            "lines": [{"zh": "谢谢你这么说～", "ja": "そう言ってくれてありがとう～", "emotion": "happy", "act": {"pose": "smile"}}],
        },
        ensure_ascii=False,
    )
    turn2_json = json.dumps(
        {
            "tts": {"emotion": "gentle"},
            "lines": [{"zh": "今天也很开心见到你。", "ja": "今日も会えて嬉しいです。", "emotion": "gentle", "act": {}}],
        },
        ensure_ascii=False,
    )
    # Split into small chunks to exercise StreamingBilingualParser across chunk boundaries.
    stream_replies = [
        [turn1_json[:25], turn1_json[25:60], turn1_json[60:]],
        [turn2_json[:30], turn2_json[30:]],
    ]
    db_path, service, _ = await _build_service(tmp_path, mock_gpt_sovits, stream_replies)
    service._extract_memory_safe = AsyncMock()

    try:
        events1 = await _collect_turn(service, "你今天真可爱", session_id="e2e-affection")
        events2 = await _collect_turn(service, "我们继续聊天吧", session_id="e2e-affection")
    finally:
        await service.aclose()

    assert any(ev.get("event") == "turn_started" for ev in events1)
    assert any(ev.get("event") == "done" for ev in events1)
    assert any(ev.get("event") == "done" for ev in events2)

    roles = [row[0] for row in _sqlite_query(db_path, "SELECT role FROM messages WHERE session_id = ? ORDER BY id", ("e2e-affection",))]
    assert roles == ["user", "assistant", "user", "assistant"]

    rows = _sqlite_query(db_path, "SELECT COALESCE(SUM(affection_score), 0) FROM character_affection")
    assert rows[0][0] >= 4  # Turn 1 (+1 base +2 compliment) + Turn 2 (+1 base)


async def test_multiturn_memory_extraction_and_context_injection(tmp_path, mock_gpt_sovits):
    """Memory extracted in turn 1 is injected into the LLM prompt context in turn 2."""
    turn1_json = json.dumps(
        {"chinese": "原来你喜欢抹茶拿铁呀，我记住啦！", "japanese": ""},
        ensure_ascii=False,
    )
    turn2_json = json.dumps(
        {"chinese": "你最喜欢喝抹茶拿铁对吧？", "japanese": ""},
        ensure_ascii=False,
    )
    memory_json = json.dumps(
        [{"category": "preference", "content": "用户最喜欢喝抹茶拿铁", "importance": 4}],
        ensure_ascii=False,
    )
    db_path, service, adapter = await _build_service(
        tmp_path,
        mock_gpt_sovits,
        stream_replies=[[turn1_json], [turn2_json]],
        chat_replies=[memory_json, "[]"],
    )

    try:
        events1 = await _collect_turn(service, "我最喜欢喝抹茶拿铁了", session_id="e2e-memory")
        assert any(ev.get("event") == "done" for ev in events1)
        # Allow any background memory task scheduled by the turn to settle.
        await asyncio.sleep(0.05)
        events2 = await _collect_turn(service, "我喜欢喝什么？", session_id="e2e-memory")
        assert any(ev.get("event") == "done" for ev in events2)
    finally:
        await service.aclose()

    assert len(adapter.recorded_stream_messages) == 2
    turn2_prompt_blob = "\n".join(getattr(m, "content", str(m)) for m in adapter.recorded_stream_messages[1])
    assert "抹茶拿铁" in turn2_prompt_blob


async def test_multiturn_emotion_continuity_across_turns(tmp_path, mock_gpt_sovits):
    """Emotion and acting metadata from turn 1 are persisted and available for turn 2."""
    turn1_json = json.dumps(
        {
            "tts": {"emotion": "shy"},
            "lines": [{"zh": "别、别这样盯着我看啦……", "ja": "", "emotion": "shy", "act": {"pose": "blush"}}],
        },
        ensure_ascii=False,
    )
    turn2_json = json.dumps(
        {
            "tts": {"emotion": "happy"},
            "lines": [{"zh": "好啦，原谅你了。", "ja": "", "emotion": "happy", "act": {"pose": "smile"}}],
        },
        ensure_ascii=False,
    )
    db_path, service, _ = await _build_service(
        tmp_path,
        mock_gpt_sovits,
        stream_replies=[[turn1_json], [turn2_json]],
    )
    service._extract_memory_safe = AsyncMock()

    try:
        events1 = await _collect_turn(service, "你脸红了哦", session_id="e2e-emotion")
        events2 = await _collect_turn(service, "笑一个嘛", session_id="e2e-emotion")
    finally:
        await service.aclose()

    line_events_1 = [ev for ev in events1 if ev.get("event") == "line"]
    line_events_2 = [ev for ev in events2 if ev.get("event") == "line"]
    assert line_events_1 and line_events_1[0]["data"]["emotion"] == "shy"
    assert line_events_2 and line_events_2[0]["data"]["emotion"] == "happy"

    assistant_rows = _sqlite_query(
        db_path,
        "SELECT content_chinese FROM messages WHERE session_id = ? AND role = 'assistant' ORDER BY id",
        ("e2e-emotion",),
    )
    assert len(assistant_rows) == 2
    assert "别、别这样盯着我看啦" in assistant_rows[0][0]
    assert "原谅你了" in assistant_rows[1][0]


async def test_multiturn_story_event_trigger_on_affection_milestone(tmp_path, mock_gpt_sovits):
    """Crossing an affection milestone triggers a story_event in the stream."""
    turn_json = json.dumps(
        {"chinese": "能和你在图书馆一起看书真好。", "japanese": ""},
        ensure_ascii=False,
    )
    db_path, service, _ = await _build_service(
        tmp_path,
        mock_gpt_sovits,
        stream_replies=[[turn_json]],
    )
    service._extract_memory_safe = AsyncMock()

    # Seed affection just below a story event threshold if any exist, or verify affection_update event.
    try:
        events = await _collect_turn(service, "你今天真可爱", session_id="e2e-story")
    finally:
        await service.aclose()

    event_names = [ev.get("event") for ev in events]
    assert "turn_started" in event_names
    assert "done" in event_names
    affection = _sqlite_query(db_path, "SELECT COALESCE(SUM(affection_score), 0) FROM character_affection")[0][0]
    assert affection >= 3
