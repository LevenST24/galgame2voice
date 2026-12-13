"""A plain-Chinese reply is voiced with text_lang zh, so its numbers must not be spelled out in Japanese kana."""

import re
from unittest.mock import patch

from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.voice_manager import VoiceManager
from tests.helpers.llm_mocks import MockStreamingLLMAdapter

_KANA = re.compile(r"[ぁ-ゖァ-ヺ]")


async def _tts_payloads(db, voice, engine, tokens):
    vm = VoiceManager(gpt_sovits_client_or_server=engine, db_path=db)
    svc = ChatService(tts_service=vm.tts_service, db_path=db)
    adapter = MockStreamingLLMAdapter(stream_chunks=list(tokens))
    with patch("galgame2voice.services.chat_service.get_llm_adapter", return_value=adapter):
        async for _ in svc.stream_chat(prompt="你好", session_id="s1", voice_profile_id=voice.id):
            pass
    return [c["payload"] for c in engine.call_history if c["endpoint"] == "/tts"]


async def test_plain_chinese_percent_is_not_sent_as_katakana(isolate_test_database, configured_voice, mock_gpt_sovits):
    payloads = await _tts_payloads(
        isolate_test_database, configured_voice, mock_gpt_sovits,
        ["这次考试的正确率超过了90%哦，", "明天气温只有-3℃，记得多穿点。"],
    )
    assert payloads
    assert [p["text_lang"] for p in payloads] == ["zh"] * len(payloads)
    texts = [p["text"] for p in payloads]
    assert not any(_KANA.search(t) for t in texts), f"Chinese voice got Japanese kana: {texts}"
