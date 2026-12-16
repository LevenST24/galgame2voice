"""End-to-end streaming chat pipeline recovery & fallback integration tests.

Covers cancellation, fallback JSON parsing, plain-text recovery, and error/retry
flows across ChatService + StreamCoordinator + StreamingBilingualParser + AffectionService.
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


async def _build_recovery_service(tmp_path: Path, mock_gpt_sovits, stream_chat_fn):
    db_path = tmp_path / "recovery_e2e.db"
    await init_db(db_path)
    tts_service = TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=tmp_path / "audio")
    service = ChatService(tts_service=tts_service, db_path=db_path)
    adapter = SimpleNamespace(
        stream_chat=stream_chat_fn,
        chat=AsyncMock(return_value=LLMResponse(content="[]")),
        api_key="synthetic-test-key",
    )
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "test-provider", "mock-model"))
    service._extract_memory_safe = AsyncMock()
    return db_path, service


async def test_midstream_cancellation_rolls_back_turn_and_skips_affection(tmp_path, mock_gpt_sovits):
    """Cancelling mid-stream stops output, withdraws the user message, and skips affection."""
    async def stream_chat(*args, **kwargs):
        yield '{"tts": {"emotion": "happy"}, "lines": [{"zh": "你好'
        raise asyncio.CancelledError

    db_path, service = await _build_recovery_service(tmp_path, mock_gpt_sovits, stream_chat)
    events = []
    try:
        try:
            async for ev in service.stream_chat(
                prompt="你今天真可爱",
                session_id="e2e-cancel-mid",
            ):
                events.append(ev)
        except asyncio.CancelledError:
            pass
    finally:
        await service.aclose()

    assert not any(ev.get("event") == "done" for ev in events)
    roles = [row[0] for row in _sqlite_query(db_path, "SELECT role FROM messages WHERE session_id = ? ORDER BY id", ("e2e-cancel-mid",))]
    assert roles == []
    affection = _sqlite_query(db_path, "SELECT COALESCE(SUM(affection_score), 0) FROM character_affection")[0][0]
    assert affection == 0


async def test_fallback_single_object_json_reply_parses_and_persists(tmp_path, mock_gpt_sovits):
    """Legacy single-object JSON without 'lines' is parsed, persisted, and earns affection."""
    payload = json.dumps({"chinese": "你好呀，欢迎回来。", "japanese": ""}, ensure_ascii=False)
    chunks = [payload[:15], payload[15:32], payload[32:]]

    async def stream_chat(*args, **kwargs):
        for chunk in chunks:
            yield chunk

    db_path, service = await _build_recovery_service(tmp_path, mock_gpt_sovits, stream_chat)
    try:
        events = [ev async for ev in service.stream_chat(prompt="我回来了", session_id="e2e-fallback-json")]
    finally:
        await service.aclose()

    assert any(ev.get("event") == "done" for ev in events)
    assistant_msgs = _sqlite_query(
        db_path,
        "SELECT content_chinese FROM messages WHERE session_id = ? AND role = 'assistant'",
        ("e2e-fallback-json",),
    )
    assert len(assistant_msgs) == 1
    assert "你好呀，欢迎回来。" in assistant_msgs[0][0]
    affection = _sqlite_query(db_path, "SELECT COALESCE(SUM(affection_score), 0) FROM character_affection")[0][0]
    assert affection >= 1


async def test_plain_text_non_json_fallback_recovery(tmp_path, mock_gpt_sovits):
    """Plain-text non-JSON LLM output recovers cleanly without crashing."""
    async def stream_chat(*args, **kwargs):
        yield "今天天气真不错呢，"
        yield "一起去散步吧。"

    db_path, service = await _build_recovery_service(tmp_path, mock_gpt_sovits, stream_chat)
    try:
        events = [ev async for ev in service.stream_chat(prompt="今天天气怎么样", session_id="e2e-plain-text")]
    finally:
        await service.aclose()

    assert any(ev.get("event") == "done" for ev in events)
    assistant_msgs = _sqlite_query(
        db_path,
        "SELECT content_chinese FROM messages WHERE session_id = ? AND role = 'assistant'",
        ("e2e-plain-text",),
    )
    assert len(assistant_msgs) == 1
    assert "今天天气真不错呢" in assistant_msgs[0][0]


async def test_empty_reply_emits_error_and_allows_clean_retry(tmp_path, mock_gpt_sovits):
    """An empty reply emits an error and rolls back, allowing a subsequent retry to succeed."""
    turn = 0

    async def stream_chat(*args, **kwargs):
        nonlocal turn
        turn += 1
        if turn == 1:
            yield json.dumps({"chinese": "", "japanese": ""})
        else:
            yield json.dumps({"chinese": "刚才走神了，现在听你说话呢。", "japanese": ""}, ensure_ascii=False)

    db_path, service = await _build_recovery_service(tmp_path, mock_gpt_sovits, stream_chat)
    try:
        events1 = [ev async for ev in service.stream_chat(prompt="你在吗", session_id="e2e-retry")]
        events2 = [ev async for ev in service.stream_chat(prompt="你在吗", session_id="e2e-retry")]
    finally:
        await service.aclose()

    assert any(ev.get("event") == "error" for ev in events1)
    assert not any(ev.get("event") == "done" for ev in events1)
    assert any(ev.get("event") == "done" for ev in events2)

    roles = [row[0] for row in _sqlite_query(db_path, "SELECT role FROM messages WHERE session_id = ? ORDER BY id", ("e2e-retry",))]
    assert roles == ["user", "assistant"]
    affection = _sqlite_query(db_path, "SELECT COALESCE(SUM(affection_score), 0) FROM character_affection")[0][0]
    assert affection >= 1
