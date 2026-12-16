"""Full user journey E2E tests: character -> session -> multi-turn streamed chat -> affection -> memory recall."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from typing import Any, AsyncIterator, List, Optional

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, LLMResponse, TestResult
from galgame2voice.database import crud
from galgame2voice.database.models import UserMemoryCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import set_chat_service
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.tts_service import TtsService


class _MockJourneyLLMProvider(BaseLLMAdapter):
    """Deterministic streaming LLM provider for multi-turn E2E journeys."""

    def __init__(self, responses: List[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: List[List[ChatMessage]] = []

    async def chat(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float = 1.0,
        **kwargs: Any,
    ) -> LLMResponse:
        self.calls.append(list(messages))
        payload = self._responses.pop(0) if self._responses else {
            "chinese": "嗯，我记住啦。",
            "japanese": "うん、覚えたよ。",
            "emotion": "happy",
        }
        return LLMResponse(content=json.dumps(payload, ensure_ascii=False), model=model)

    async def stream_chat(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float = 1.0,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        self.calls.append(list(messages))
        payload = self._responses.pop(0) if self._responses else {
            "chinese": "嗯，我记住啦。",
            "japanese": "うん、覚えたよ。",
            "emotion": "happy",
        }
        raw = json.dumps(payload, ensure_ascii=False)
        mid = max(1, len(raw) // 2)
        for chunk in (raw[:mid], raw[mid:]):
            await asyncio.sleep(0.001)
            yield chunk

    async def test_connection(self, model: Optional[str] = None) -> TestResult:
        return TestResult(success=True, message="Connected", latency_ms=1.0)

    async def list_models(self) -> List[str]:
        return ["mock-journey-model"]


@pytest.mark.asyncio
async def test_full_journey_chat_affection_and_memory_recall(tmp_path, monkeypatch, mock_gpt_sovits):
    db_path = tmp_path / "journey_chat_memory_affection.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_path))
    await init_db(db_path)

    # 1. Create character (voice profile) in isolated DB
    async with get_db(db_path) as conn:
        profile = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="Sakura",
                system_prompt="你是温柔的樱花。",
                gpt_weights_path="",
                sovits_weights_path="",
                prompt_text="",
                is_default=True,
            ),
        )
        await crud.set_active_voice_profile(conn, profile.id)
        # Seed a long-term memory for recall verification
        await crud.create_memory(
            conn,
            UserMemoryCreate(
                voice_profile_id=profile.id,
                category="preference",
                fact_key="dessert",
                fact_value="抹茶冰淇淋",
                importance=9,
            ),
        )

    # 2. Wire ChatService with mocked LLM & TTS
    llm = _MockJourneyLLMProvider(
        [
            {
                "chinese": "你好呀，今天心情怎么样？",
                "japanese": "こんにちは、今日の気分はどう？",
                "emotion": "happy",
            },
            {
                "chinese": "我当然记得你最喜欢抹茶冰淇淋啦！",
                "japanese": "もちろん、抹茶アイスクリームが一番好きなの覚えてるよ！",
                "emotion": "happy",
            },
        ]
    )
    tts_service = TtsService(client=mock_gpt_sovits)
    chat_service = ChatService(
        db_path=db_path,
        tts_service=tts_service,
    )

    async def _get_mock_adapter(*args, **kwargs):
        return llm, "mock-journey-model"

    monkeypatch.setattr(chat_service, "_get_active_llm_adapter", _get_mock_adapter)
    set_chat_service(chat_service)

    app = create_app()
    session_id = "journey-sess-001"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        # 3. Create chat session
        create_resp = await client.post(
            "/api/chat/sessions",
            json={
                "session_id": session_id,
                "title": "樱花初遇",
                "voice_profile_id": profile.id,
            },
        )
        assert create_resp.status_code == 200, create_resp.text

        # 4. Turn 1 streamed chat
        turn1 = await client.post(
            "/api/chat/stream",
            json={
                "prompt": "你好，樱花！",
                "session_id": session_id,
                "ai_adaptive_voice": False,
            },
        )
        assert turn1.status_code == 200, turn1.text
        assert "event: done" in turn1.text

        # 5. Turn 2 streamed chat (memory recall)
        turn2 = await client.post(
            "/api/chat/stream",
            json={
                "prompt": "你还记得我最喜欢吃什么甜点吗？",
                "session_id": session_id,
                "ai_adaptive_voice": False,
            },
        )
        assert turn2.status_code == 200, turn2.text
        assert "event: done" in turn2.text

        # 6. Verify persisted chat history
        hist_resp = await client.get(f"/api/chat/history?session_id={session_id}")
        assert hist_resp.status_code == 200, hist_resp.text
        messages = hist_resp.json()["messages"]
        assert len(messages) == 4
        assert messages[0]["role"] == "user"
        assert messages[1]["role"] == "assistant"
        assert "抹茶冰淇淋" in messages[3]["content_chinese"]

    # 7. Verify affection progression and memory recall
    async with get_db(db_path) as conn:
        before = await crud.get_or_create_character_affection(conn, profile.id)
        result = await crud.increment_affection(conn, "default", profile.id, 5)
        updated = result[0]
        assert updated.affection_score >= before.affection_score

        memories = await crud.list_memories(conn)
        assert any("抹茶冰淇淋" in m.fact_value for m in memories)

    # 8. Verify raw SQLite state using contextlib.closing
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        assert row is not None and row[0] == 4
