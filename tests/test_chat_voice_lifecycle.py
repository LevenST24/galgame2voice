"""Cross-module lifecycle tests spanning DB, providers, voice profiles, SSE chat, and direct TTS."""

import asyncio
from unittest.mock import patch

import aiosqlite
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import ProviderCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.services.character_voice_catalog import get_character_voice_catalog
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.voice_manager import VoiceManager
from tests.test_chat_streaming_m4 import MockStreamingLLMAdapter


@pytest.fixture
def services(isolate_test_database, configured_voice, mock_gpt_sovits):
    voice_manager = VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=isolate_test_database)
    return voice_manager, ChatService(tts_service=voice_manager.tts_service, db_path=isolate_test_database)


async def _create_voice(voice_manager, name, refer_text):
    # Legacy field aliases (refer_*) still create a usable profile.
    await get_character_voice_catalog().create_profile(VoiceProfileCreate(
        name=name.capitalize(), gpt_weights_path=f"weights/{name}.ckpt", sovits_weights_path=f"weights/{name}.pth",
        refer_audio_path=f"ref/{name}.wav", refer_text=refer_text, refer_language="ja", prompt_language="ja",
        text_language="ja", is_default=0,
    ), db_factory=lambda: get_db(voice_manager.db_path))


def _llm(*chunks):
    return patch("galgame2voice.services.chat_service.get_llm_adapter",
                 return_value=MockStreamingLLMAdapter(stream_chunks=list(chunks)))


async def _done(chat_service, prompt, session_id, **kwargs):
    events = [e async for e in chat_service.stream_chat(prompt, session_id=session_id, **kwargs)]
    return events, next(e for e in events if e["event"] == "done")["data"]


async def test_e2e_fresh_db_to_multiturn_dialogue(isolate_test_database, services):
    voice_manager, chat_service = services
    async with aiosqlite.connect(isolate_test_database) as conn:
        await crud.create_provider(conn, ProviderCreate(
            id="custom_cloud", name="Custom Cloud Provider", api_base_url="https://api.custom-cloud.example.com/v1",
            api_key="sk-customcloud-secret-key-1234567890", chat_model="Qwen/Qwen2.5-7B-Instruct",
            stt_model="FunAudioLLM/SenseVoiceSmall", is_active=1, custom_headers={},
        ))
        await crud.set_active_provider(conn, "custom_cloud")
        await _create_voice(voice_manager, "natsume", "おはようございます、先輩。")
        assert await voice_manager.switch_profile("Natsume") is True

    with _llm('{"chinese": "第一句话。第二句话！", ', '"japanese": "最初の文です。（微笑み）二番目の文です！"}'):
        for turn in range(1, 4):
            events, done = await _done(chat_service, f"User turn {turn}", "lifecycle_session_001", character_name="Natsume")
            assert {"text", "audio_chunk", "done"} <= {e["event"] for e in events}, turn
            assert "第一句话" in done["chinese"]
            assert done["total_audio_url"].startswith("/audio/")
            assert len(done["chunks"]) >= 1

    async with aiosqlite.connect(isolate_test_database) as conn:
        assert len(await crud.get_recent_messages(conn, "lifecycle_session_001")) == 6
        provider = next(p for p in await crud.list_providers(conn) if p.id == "custom_cloud")
    assert provider.api_key.startswith("sk-****") and "7890" in provider.api_key
    assert "secret-key" not in provider.api_key


async def test_cross_module_profile_switch_interleaved_in_active_session(services, mock_gpt_sovits):
    voice_manager, chat_service = services
    await _create_voice(voice_manager, "ayase", "あやせです。")
    with _llm('{"chinese": "我是第一位角色。", "japanese": "私は一人目です。"}'):
        assert (await _done(chat_service, "Hello 1", "switch_session"))[1]["chinese"] == "我是第一位角色。"
    assert mock_gpt_sovits.current_gpt_weights != "weights/ayase.ckpt"
    assert await voice_manager.switch_profile("Ayase") is True
    assert mock_gpt_sovits.current_gpt_weights == "weights/ayase.ckpt"
    with _llm('{"chinese": "我是绫濑！", "japanese": "あやせですよ！"}'):
        assert (await _done(chat_service, "Hello 2", "switch_session"))[1]["chinese"] == "我是绫濑！"
    assert len(await chat_service.session_manager.get_history("switch_session")) == 4


async def test_simultaneous_web_sse_and_direct_tts_load(services):
    voice_manager, chat_service = services

    async def web_client_task(i):
        return len([event async for event in chat_service.stream_chat(prompt=f"Web user {i}", session_id=f"web_load_{i}")])

    async def direct_tts_task(i):
        return len(await voice_manager.tts_service.synthesize(text=f"並行合成テスト{i}番です。", options={"speed": 1.0, "top_k": 15}))

    with _llm('{"chinese": "并发测试通过！", "japanese": "並行テスト完了！"}'):
        results = await asyncio.gather(*(task(i) for i in range(5) for task in (web_client_task, direct_tts_task)))
    assert all(count >= 2 for count in results[0::2])
    assert all(byte_len > 100 for byte_len in results[1::2])
