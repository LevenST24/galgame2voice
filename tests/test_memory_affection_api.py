"""Chat-driven long-term memory extraction and character affection progression over the HTTP stream."""

import asyncio
from contextlib import closing
import json
import sqlite3

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import get_chat_service
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.memory_service import MemoryService


@pytest.fixture
async def client(isolate_test_database):
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, is_default) "
            "VALUES (1, 'default_char', 'default.ckpt', 'default.pth', 'default.wav', 'テスト', 1);")
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as c:
        yield c


def _reply(monkeypatch, *chunks):
    class MockStreamAdapter:
        async def stream_chat(self, messages, model=None, **kwargs):
            for chunk in chunks:
                yield chunk

    async def _mock_get_adapter(self_cs, conn=None, provider_id=None):
        return MockStreamAdapter(), "mock-model"

    monkeypatch.setattr(ChatService, "_get_active_llm_adapter", _mock_get_adapter)


async def test_chat_stream_affection_and_fact_recording(client, isolate_test_database, monkeypatch):
    _reply(monkeypatch, '{"chinese": "你好昂晴，我是四季夏目。请多关照！", "japanese": "こんにちは、昂晴。四季ナツメです。"}')
    # Fact extraction runs in a background task after the reply; delay it the way a busy runner can.
    extract = MemoryService.process_user_message

    async def _slow_extract(self_ms, **kwargs):
        await asyncio.sleep(0.2)
        return await extract(self_ms, **kwargs)

    monkeypatch.setattr(MemoryService, "process_user_message", _slow_extract)
    res = await client.post("/api/chat/stream", json={"prompt": "你好呀，我叫昂晴。", "session_id": "sess_aff_test"})
    assert res.status_code == 200
    done_payloads = [
        json.loads(line.split("data:", 1)[1].strip())
        for block in res.text.split("\n\n") if "event: done" in block
        for line in block.splitlines() if line.startswith("data:")
    ]
    assert done_payloads, res.text
    data = done_payloads[-1]
    assert data["chinese"] == "你好昂晴，我是四季夏目。请多关照！"
    assert data["affection"]["score"] >= 1
    assert data["affection"]["level"] == 1

    await get_chat_service().aclose()  # waits for the background extraction
    async with get_db(isolate_test_database) as conn:
        mems = await crud.list_memories(conn, user_id="default_user")
    assert any(m.fact_key == "player_name" and m.fact_value == "昂晴" for m in mems), mems


async def test_chat_stream_done_event_contains_affection(client, monkeypatch):
    _reply(monkeypatch, '{"chinese": "枣子姐才不是我的名字呢！", ', '"japanese": "その名前で呼ばないでって言ってるでしょ！"}')
    res = await client.post("/api/chat/stream", json={"prompt": "枣子姐最可爱了！", "session_id": "sess_stream_egg"})
    assert res.status_code == 200
    assert "event: done" in res.text and "affection" in res.text and "tsundere" in res.text
