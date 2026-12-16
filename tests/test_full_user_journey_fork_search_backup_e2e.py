"""Full user journey E2E tests: chat -> search -> fork -> backup export & restore."""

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
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import set_chat_service
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.tts_service import TtsService


class _MockForkJourneyLLMProvider(BaseLLMAdapter):
    """Deterministic streaming LLM provider for fork/search/backup E2E journeys."""

    def __init__(self, responses: List[dict[str, Any]]) -> None:
        self._responses = list(responses)

    async def chat(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float = 1.0,
        **kwargs: Any,
    ) -> LLMResponse:
        payload = self._responses.pop(0) if self._responses else {
            "chinese": "好的，我们继续。",
            "japanese": "はい、続けましょう。",
            "emotion": "neutral",
        }
        return LLMResponse(content=json.dumps(payload, ensure_ascii=False), model=model)

    async def stream_chat(
        self,
        messages: List[ChatMessage],
        model: str,
        temperature: float = 1.0,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        payload = self._responses.pop(0) if self._responses else {
            "chinese": "好的，我们继续。",
            "japanese": "はい、続けましょう。",
            "emotion": "neutral",
        }
        raw = json.dumps(payload, ensure_ascii=False)
        mid = max(1, len(raw) // 2)
        for chunk in (raw[:mid], raw[mid:]):
            await asyncio.sleep(0.001)
            yield chunk

    async def test_connection(self, model: Optional[str] = None) -> TestResult:
        return TestResult(success=True, message="Connected", latency_ms=1.0)

    async def list_models(self) -> List[str]:
        return ["mock-fork-model"]


@pytest.mark.asyncio
async def test_full_journey_search_fork_and_backup_restore(tmp_path, monkeypatch, mock_gpt_sovits):
    db_path = tmp_path / "journey_fork_search_backup.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_path))
    await init_db(db_path)

    async with get_db(db_path) as conn:
        profile = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="Yuki",
                system_prompt="你是冷静的雪。",
                gpt_weights_path="",
                sovits_weights_path="",
                prompt_text="",
                is_default=True,
            ),
        )
        await crud.set_active_voice_profile(conn, profile.id)

    llm = _MockForkJourneyLLMProvider(
        [
            {
                "chinese": "今晚的星空真美，一起看流星雨吧。",
                "japanese": "今夜の星空は本当に綺麗だね、一緒に流星群を見よう。",
                "emotion": "happy",
            },
            {
                "chinese": "在新的分支里，我们去海边散步吧。",
                "japanese": "新しい分岐では、海辺を散歩しよう。",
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
        return llm, "mock-fork-model"

    monkeypatch.setattr(chat_service, "_get_active_llm_adapter", _get_mock_adapter)
    set_chat_service(chat_service)

    app = create_app()
    orig_session_id = "journey-orig-001"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        # 1. Create session and run a streamed turn
        create_resp = await client.post(
            "/api/chat/sessions",
            json={
                "session_id": orig_session_id,
                "title": "星空约定",
                "voice_profile_id": profile.id,
            },
        )
        assert create_resp.status_code == 200, create_resp.text

        stream_resp = await client.post(
            "/api/chat/stream",
            json={
                "prompt": "今晚一起去看流星雨吗？",
                "session_id": orig_session_id,
                "ai_adaptive_voice": False,
            },
        )
        assert stream_resp.status_code == 200, stream_resp.text
        assert "event: done" in stream_resp.text

        # 2. Search for keyword across sessions
        search_resp = await client.get("/api/chat/search", params={"q": "流星雨"})
        assert search_resp.status_code == 200, search_resp.text
        results = search_resp.json()["results"]
        assert len(results) >= 1
        assert any(r["session_id"] == orig_session_id for r in results)

        # 3. Fork the session into a new branch
        fork_resp = await client.post(
            f"/api/chat/sessions/{orig_session_id}/fork",
            json={"title": "海边分支"},
        )
        assert fork_resp.status_code == 200, fork_resp.text
        forked_session_id = fork_resp.json()["session"]["id"]
        assert forked_session_id != orig_session_id

        # Continue conversation on the forked session
        fork_stream = await client.post(
            "/api/chat/stream",
            json={
                "prompt": "那我们改去海边吧！",
                "session_id": forked_session_id,
                "ai_adaptive_voice": False,
            },
        )
        assert fork_stream.status_code == 200, fork_stream.text
        assert "event: done" in fork_stream.text

        # 4. Export full portable backup
        export_resp = await client.get("/api/chat/export")
        assert export_resp.status_code == 200, export_resp.text
        backup_payload = export_resp.json()
        exported_ids = {s["id"] for s in backup_payload["sessions"]}
        assert orig_session_id in exported_ids
        assert forked_session_id in exported_ids

        # 5. Delete original session, then restore it from backup
        del_resp = await client.delete(f"/api/chat/sessions/{orig_session_id}")
        assert del_resp.status_code == 200, del_resp.text

        orig_backup = next(s for s in backup_payload["sessions"] if s["id"] == orig_session_id)
        restored_id = "s_journey_restored_001"
        import_resp = await client.post(
            "/api/chat/import",
            json={
                "sessions": [
                    {
                        **orig_backup,
                        "id": restored_id,
                        "created_at": orig_backup["createdAt"],
                        "updated_at": orig_backup["updatedAt"],
                    }
                ]
            },
        )
        assert import_resp.status_code == 200, import_resp.text

        restored_hist = await client.get(f"/api/chat/history?session_id={restored_id}")
        assert restored_hist.status_code == 200, restored_hist.text
        assert len(restored_hist.json()["messages"]) == 2

    # 6. Verify raw SQLite state using contextlib.closing
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE id IN (?, ?)",
            (forked_session_id, restored_id),
        ).fetchone()
        assert row is not None and row[0] == 2
