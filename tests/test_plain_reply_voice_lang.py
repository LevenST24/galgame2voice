"""A reply the model wrote as plain Chinese is voiced as Chinese, not read by the Japanese front-end."""

from unittest.mock import patch

import pytest

from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.voice_manager import VoiceManager
from tests.helpers.llm_mocks import MockStreamingLLMAdapter


async def _tts_payloads(db, voice, engine, tokens):
    vm = VoiceManager(gpt_sovits_client_or_server=engine, db_path=db)
    svc = ChatService(tts_service=vm.tts_service, db_path=db)
    adapter = MockStreamingLLMAdapter(stream_chunks=list(tokens))
    with patch("galgame2voice.services.chat_service.get_llm_adapter", return_value=adapter):
        async for _ in svc.stream_chat(prompt="你好", session_id="s1", voice_profile_id=voice.id):
            pass
    return [c["payload"] for c in engine.call_history if c["endpoint"] == "/tts"]


@pytest.mark.parametrize("tokens", [
    ["你好呀，今天过得", "怎么样？我一直在等你呢。"],
    ["中文：你好呀，今天过得怎么样？", "我一直在等你呢。"],
])
async def test_plain_chinese_reply_is_voiced_as_chinese(isolate_test_database, configured_voice, mock_gpt_sovits, tokens):
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, tokens)
    assert payloads
    assert [p["text_lang"] for p in payloads] == ["zh"] * len(payloads)


async def test_kanji_only_japanese_line_stays_japanese(isolate_test_database, configured_voice, mock_gpt_sovits):
    reply = (
        '{"tts":{"speed":1,"temp":1,"emotion":"gentle"},"lines":['
        '{"zh":"明白了。","ja":"了解。","emotion":"gentle"},'
        '{"zh":"真的吗？","ja":"本当？","emotion":"gentle"}]}'
    )
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, [reply])
    assert [p["text_lang"] for p in payloads] == ["ja", "ja"]


async def test_plain_chinese_reply_with_stage_cue_persists_matching_zh_and_ja(
    isolate_test_database, configured_voice, mock_gpt_sovits
):
    from galgame2voice.database import crud
    from galgame2voice.database.session import get_db

    payloads = await _tts_payloads(
        isolate_test_database, configured_voice, mock_gpt_sovits, ["（微笑）你好呀，今天过得怎么样？"]
    )
    assert payloads and [p["text_lang"] for p in payloads] == ["zh"] * len(payloads)
    async with get_db(isolate_test_database) as conn:
        messages = await crud.get_recent_messages(conn, "s1", limit=2)
    assistant = next(m for m in messages if m.role == "assistant")
    assert assistant.content_chinese == "你好呀，今天过得怎么样？"
    assert assistant.content_japanese == assistant.content_chinese


async def test_lines_reply_with_chinese_copied_into_ja_is_voiced_as_chinese(
    isolate_test_database, configured_voice, mock_gpt_sovits
):
    reply = (
        '{"tts":{"speed":1,"temp":1,"emotion":"gentle"},"lines":['
        '{"zh":"早上好！你今天过得怎么样？","ja":"早上好！你今天过得怎么样？","emotion":"happy"},'
        '{"zh":"真的吗？","ja":"本当？","emotion":"gentle"}]}'
    )
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, [reply])
    assert [p["text_lang"] for p in payloads] == ["zh", "ja"]


async def test_lines_reply_kanji_japanese_with_chinese_cues_stays_japanese(
    isolate_test_database, configured_voice, mock_gpt_sovits
):
    reply = (
        '{"tts":{"speed":1,"temp":1,"emotion":"gentle"},"lines":['
        '{"zh":"没关系。","ja":"大丈夫","emotion":"gentle"},'
        '{"zh":"早上好。","ja":"おはよう","emotion":"happy"},'
        '{"zh":"（叹气）真的吗？","ja":"（叹气）本当？","emotion":"sad"},'
        '{"zh":"明白了。","ja":"了解。（中文：你明白了）","emotion":"gentle"},'
        '{"zh":"你今天过得怎么样？","ja":"你今天过得怎么样？(・∀・)ノ","emotion":"happy"}]}'
    )
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, [reply])
    assert [p["text_lang"] for p in payloads] == ["ja", "ja", "ja", "ja", "zh"]


@pytest.mark.parametrize("tokens", [
    ['{"chinese":"早上好！你今天过得怎么样？","japanese":"早上好！你今天过得怎么样？","emotion":"happy"}'],
    ['{"chinese": "你今天过得', '怎么样？", "japanese": "你今天', '过得怎么样？"}'],
    ['{"chinese":"你今天过得怎么样？","japanese":"（ふふっ）你今天过得怎么样？(・∀・)ノ","emotion":"happy"}'],
])
async def test_json_reply_with_chinese_copied_into_japanese_is_voiced_as_chinese(
    isolate_test_database, configured_voice, mock_gpt_sovits, tokens
):
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, tokens)
    assert payloads
    assert [p["text_lang"] for p in payloads] == ["zh"] * len(payloads)


@pytest.mark.parametrize("reply", [
    '{"chinese":"明白了。","japanese":"了解。","emotion":"gentle"}',
    '{"chinese":"没关系。","japanese":"大丈夫","emotion":"gentle"}',
    '{"chinese":"（叹气）真的吗？","japanese":"（叹气）本当？","emotion":"sad"}',
])
async def test_json_reply_with_kanji_only_japanese_stays_japanese(
    isolate_test_database, configured_voice, mock_gpt_sovits, reply
):
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, [reply])
    assert [p["text_lang"] for p in payloads] == ["ja"]


async def test_streamed_json_kanji_only_first_sentence_shared_with_chinese_stays_japanese(
    isolate_test_database, configured_voice, mock_gpt_sovits
):
    # 了解。 opens both fields; the Japanese goes on with kana, so it is Japanese all along.
    tokens = ['{"chinese": "了解。那我们走吧。", "japanese": "了解。', 'じゃあ行こう。"}']
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, tokens)
    assert payloads
    assert {p["text_lang"] for p in payloads} == {"ja"}


async def test_json_reply_with_chinese_sentence_after_kana_greeting_voices_each_language(
    isolate_test_database, configured_voice, mock_gpt_sovits
):
    reply = '{"chinese":"早安！你今天过得怎么样？","japanese":"おはよう！你今天过得怎么样？","emotion":"happy"}'
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, [reply])
    assert [p["text_lang"] for p in payloads] == ["ja", "zh"]


async def test_json_reply_with_kanji_and_chinese_cue_after_kana_stays_japanese(
    isolate_test_database, configured_voice, mock_gpt_sovits
):
    reply = '{"chinese":"早安！（叹气）真的吗？","japanese":"おはよう！（叹气）本当？","emotion":"sad"}'
    payloads = await _tts_payloads(isolate_test_database, configured_voice, mock_gpt_sovits, [reply])
    assert [p["text_lang"] for p in payloads] == ["ja", "ja"]


@pytest.mark.parametrize(("text", "expected"), [
    ("了解。", False),
    ("大丈夫", False),
    ("本当？", False),
    ("おはよう", False),
    ("最高！", False),
    ("絶対無理！", False),
    ("曖昧", False),
    ("憂鬱", False),
    ("（叹气）本当？", False),
    ("（脸红）大丈夫。", False),
    ("*叹气* 本当？", False),
    ("了解。（中文：你明白了）", False),
    ("大丈夫（中文：没关系）", False),
    ("<think>让我想想</think>了解。", False),
    ("你今天过得怎么样？", True),
    ("你今天过得怎么样？(・∀・)ノ", True),
    ("（ふふっ）你今天过得怎么样？", True),
    ("你喜欢绫地宁宁吗？", True),
    ("<think>おはよう</think>你今天过得怎么样？", True),
])
def test_is_chinese_voice_text_edge_cases(text, expected):
    from galgame2voice.utils.japanese_phonetics import is_chinese_voice_text

    assert is_chinese_voice_text(text) is expected
