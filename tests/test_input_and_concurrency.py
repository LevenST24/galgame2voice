"""Input validation, rate limiting integration, and DB concurrency fixes."""

import asyncio

import httpx
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import UserMemoryCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import set_chat_service
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient, resolve_tts_options, validate_user_tts_options
from galgame2voice.services.tts_service import TtsService
from tests.test_chat_streaming_m4 import MockStreamingLLMAdapter


@pytest.fixture
async def client(isolate_test_database):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as c:
        yield c


@pytest.mark.parametrize("body", [
    {"prompt": "a" * 4001},
    {"prompt": "hi", "session_id": "s" * 200},
    {"prompt": "hi", "tts_options": {"speed": -5}},
    {"prompt": "hi", "tts_options": {"top_k": 9999}},
    {"prompt": "hi", "tts_options": {"ref_audio_path": "C:\\x\x00.wav"}},
    {"prompt": "  "},
], ids=["prompt-over-limit", "oversized-session-id", "tts-speed", "tts-top-k", "null-byte", "empty-prompt"])
async def test_invalid_chat_stream_request_returns_422(client, body):
    assert (await client.post("/api/chat/stream", json=body)).status_code == 422


def test_validate_user_tts_options_rejects_out_of_range():
    for options in ({"speed": 99}, {"temperature": "not-a-number"}):
        with pytest.raises(ValueError):
            validate_user_tts_options(options)
    assert validate_user_tts_options({"speed": 1.5}) == {"speed": 1.5}
    assert validate_user_tts_options(None) == {}


def test_resolve_tts_options_clamps_values():
    resolved = resolve_tts_options({"speed": 100, "top_k": 0, "temperature": 50})
    assert (resolved["speed_factor"], resolved["top_k"], resolved["temperature"]) == (3.0, 1, 2.0)


async def test_special_characters_and_html_injection_in_prompt(temp_db_path, mock_gpt_sovits, tmp_path):
    app = create_app()
    chat_service = ChatService(tts_service=TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=tmp_path),
                               db_path=temp_db_path)
    adapter = MockStreamingLLMAdapter(stream_chunks=[
        '{"chinese": "<script>alert(\'xss\')</script> & 特殊字符", "japanese": "<script>alert(\'xss\')</script> & 日本語"}'
    ])

    async def _mock_adapter(*args, **kwargs):
        return (adapter, "adv-model")

    chat_service._get_active_llm_adapter = _mock_adapter
    set_chat_service(chat_service)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080") as c:
        resp = await c.post("/api/chat/stream", json={
            "prompt": "<script>alert('xss')</script> & 特殊字符 < > & \" '", "session_id": "xss-test"})
    assert resp.status_code == 200
    assert "event: text" in resp.text and "event: done" in resp.text


async def test_concurrent_memory_upsert_creates_single_row(isolate_test_database):
    async def worker():
        async with get_db(isolate_test_database) as conn:
            return await crud.upsert_memory(conn, UserMemoryCreate(
                user_id="u1", character_id=1, fact_key="likes_coffee", fact_value="喜欢加糖的咖啡"))

    results = await asyncio.gather(*[worker() for _ in range(10)])
    async with get_db(isolate_test_database) as conn:
        conn.row_factory = None
        count = (await (await conn.execute(
            "SELECT COUNT(*) FROM user_memories WHERE user_id='u1' AND fact_key='likes_coffee';")).fetchone())[0]
    assert count == 1
    assert all(r.id for r in results)


async def test_concurrent_affection_increments_not_lost(isolate_test_database):
    async def worker():
        async with get_db(isolate_test_database) as conn:
            return await crud.increment_affection(conn, "u1", 1, 3)

    results = await asyncio.gather(*[worker() for _ in range(10)])
    async with get_db(isolate_test_database) as conn:
        row = await (await conn.execute(
            "SELECT interaction_count, daily_points_earned FROM character_affection WHERE user_id='u1' AND character_id=1;"
        )).fetchone()
    # No lost updates; the daily cap of 15 holds exactly (10 x 3 = 30 requested) and matches what callers saw.
    assert (row[0], row[1]) == (10, 15)
    assert sum(r[1] for r in results) == 15
