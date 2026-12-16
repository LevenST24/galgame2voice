import asyncio
import json
from typing import Any, AsyncIterator, List, Optional

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, LLMResponse, TestResult
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import ChatRequest, set_chat_service
from galgame2voice.services.chat_service import ChatService, StreamingBilingualParser
from galgame2voice.services.gpt_sovits_client import (
    DYNAMIC_SPEED_MAX,
    DYNAMIC_SPEED_MIN,
    DYNAMIC_TEMP_MAX,
    DYNAMIC_TEMP_MIN,
    GptSovitsClient,
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
    resolve_tts_options,
)
from galgame2voice.services.tts_service import TtsService


class MockDynamicLLMAdapter(BaseLLMAdapter):
    def __init__(self):
        super().__init__(api_key="sk-test-dynamic", base_url="http://mock-dynamic-llm")
        self.stream_chunks = [
            '{"tts": {"speed": 1.25, "temp": 0.85, "emotion": "tsundere"}, ',
            '"chinese": "哼！才不是为了你特意过来的呢！", ',
            '"japanese": "べ、別にアンタのために来たんじゃないんだからね！"}'
        ]

    async def chat(self, messages: List[ChatMessage], model: str, temperature: float = 1.0, **kwargs: Any) -> LLMResponse:
        return LLMResponse(content=json.dumps({
            "tts": {"speed": 1.15, "temp": 0.90, "emotion": "shy"},
            "chinese": "那个……能一直留在我身边吗？",
            "japanese": "あの……ずっとそばにいてくれますか？"
        }, ensure_ascii=False))

    async def stream_chat(self, messages: List[ChatMessage], model: str, temperature: float = 1.0, **kwargs: Any) -> AsyncIterator[str]:
        for chunk in self.stream_chunks:
            await asyncio.sleep(0.002)
            yield chunk

    async def test_connection(self, model: Optional[str] = None) -> TestResult:
        return TestResult(success=True, message="Connected", latency_ms=5.0)

    async def list_models(self) -> List[str]:
        return ["mock-chat"]


def test_prosody_bounds_constants():
    assert (DYNAMIC_SPEED_MIN, DYNAMIC_SPEED_MAX, DYNAMIC_TEMP_MIN, DYNAMIC_TEMP_MAX) == (0.50, 1.50, 0.60, 1.20)


@pytest.mark.parametrize(
    "value,kwargs,expected",
    [
        (1.0, {}, 1.0), (0.70, {}, 0.70), (1.35, {}, 1.35), (1.154, {}, 1.154),
        (0.1, {}, DYNAMIC_SPEED_MIN), (-5.0, {}, DYNAMIC_SPEED_MIN),
        (2.0, {}, DYNAMIC_SPEED_MAX), (999.0, {}, DYNAMIC_SPEED_MAX),
        (None, {"fallback": 1.0}, 1.0), ("invalid", {"fallback": 0.9}, 0.9),
        (float("nan"), {"fallback": 1.0}, 1.0), (float("inf"), {"fallback": 1.0}, 1.0), ({}, {"fallback": 1.1}, 1.1),
    ],
)
def test_clamp_dynamic_speed(value, kwargs, expected):
    assert clamp_dynamic_speed(value, **kwargs) == expected


@pytest.mark.parametrize(
    "value,kwargs,expected",
    [
        (1.0, {}, 1.0), (0.60, {}, 0.60), (1.20, {}, 1.20), (0.85, {}, 0.85),
        (0.0, {}, DYNAMIC_TEMP_MIN), (-1.0, {}, DYNAMIC_TEMP_MIN),
        (1.8, {}, DYNAMIC_TEMP_MAX), (10.0, {}, DYNAMIC_TEMP_MAX),
        (None, {"fallback": 1.0}, 1.0), ("bad", {"fallback": 0.75}, 0.75),
        (float("nan"), {"fallback": 1.0}, 1.0), (float("inf"), {"fallback": 1.0}, 1.0),
    ],
)
def test_clamp_dynamic_temperature(value, kwargs, expected):
    assert clamp_dynamic_temperature(value, **kwargs) == expected


def _parse(raw):
    parser = StreamingBilingualParser()
    parser.feed_chunk(raw)
    return parser, parser.finalize()


def test_parser_early_extraction_before_japanese_completes():
    parser = StreamingBilingualParser()
    parser.feed_chunk('{"tts": {"speed": 1.1, "temp": 0.9, "emotion": "happy"}, "chinese": "你好')
    assert (parser.tts_speed, parser.tts_temperature, parser.tts_emotion) == (1.1, 0.9, "happy")
    merged = parser.get_dynamic_tts_options({"speed": 0.8, "temperature": 0.7, "top_k": 15}, adaptive_enabled=True)
    assert (merged["speed"], merged["temperature"], merged["top_k"], merged["emotion"]) == (1.1, 0.9, 15, "happy")
    _delta, sentences = parser.feed_chunk('！", "japanese": "こんにちは！"}')
    assert sentences == ["こんにちは！"]


def test_parser_adaptive_disabled_preserves_base_options():
    parser, _ = _parse('{"tts": {"speed": 1.3, "temp": 0.65, "emotion": "sad"}, "chinese": "呜...", "japanese": "うう..."}')
    fixed_opts = parser.get_dynamic_tts_options({"speed": 0.95, "temperature": 1.0, "top_p": 0.9}, adaptive_enabled=False)
    assert (fixed_opts["speed"], fixed_opts["temperature"]) == (0.95, 1.0)
    assert "emotion" not in fixed_opts


def test_parser_backward_compatible_without_tts_field():
    parser, (zh, ja, _) = _parse('{"chinese": "早安。", "japanese": "おはよう。"}')
    assert (zh, ja) == ("早安。", "おはよう。")
    assert (parser.tts_speed, parser.tts_temperature, parser.tts_emotion) == (None, None, None)
    base_opts = {"speed": 1.0, "temperature": 1.0}
    assert parser.get_dynamic_tts_options(base_opts, adaptive_enabled=True) == base_opts


def test_parser_markdown_code_block_and_aliases():
    parser, (zh, ja, _) = _parse(
        "```json\n{\n"
        '  "tts": {"speed_factor": 1.22, "temperature": 1.12, "emotion": "gentle"},\n'
        '  "chinese": "请慢用。\\n",\n'
        '  "japanese": "召し上がれ。\\n"\n'
        "}\n```"
    )
    assert "请慢用" in zh
    assert "召し上がれ" in ja
    assert (parser.tts_speed, parser.tts_temperature, parser.tts_emotion) == (1.22, 1.12, "gentle")


def test_parser_extracts_string_numbers_and_negative_numbers():
    parser, (zh, ja, _) = _parse(
        '{"tts": {"speed": "-0.5", "temp": "1.8", "emotion": "happy"}, "chinese": "测试", "japanese": "テスト"}'
    )
    assert (zh, ja) == ("测试", "テスト")
    assert parser.tts_speed == DYNAMIC_SPEED_MIN
    assert parser.tts_temperature == DYNAMIC_TEMP_MAX
    assert parser.tts_emotion == "happy"


def test_parser_extracts_chinese_emotion_names():
    parser, _ = _parse('{"tts": {"speed": 1.1, "temp": 0.9, "emotion": "傲娇"}, "chinese": "哼！", "japanese": "フン！"}')
    assert parser.tts_emotion == "tsundere"
    assert parser.get_emotion() == "tsundere"


def test_lines_tts_defaults_clamps_and_user_overrides():
    lines = [
        {"index": 900, "zh": '你好，"小猫"。\\路径\n下一句😀', "ja": 'こんにちは、猫です。次です。😀',
         "emotion": "shy", "act": {"face": "smile", "motion": "nod", "blush": False}},
        {"zh": "再见。", "ja": "さようなら。", "emotion": "cool", "act": {"fx": None}},
    ]
    ja = "".join(line["ja"] for line in lines)
    parser, _ = _parse(json.dumps({"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, "lines": lines}, ensure_ascii=False))
    options = parser.get_dynamic_tts_options({"speed_factor": 1.2, "temp": 0.8}, sentence_text=ja)
    assert (options["speed_factor"], options["temp"]) == (1.2, 0.8)
    options = parser.get_dynamic_tts_options(sentence_text=ja)
    assert (options["speed"], options["temperature"]) == (1.05, 0.95)
    parser, _ = _parse(json.dumps({"tts": {"speed": 999, "temp": -999}, "lines": lines}))
    assert parser.tts_speed < 999 and parser.tts_temperature > -999


@pytest.mark.parametrize("adaptive", [True, False])
def test_sanitize_and_resolve_clamp_only_when_adaptive(tmp_path, adaptive):
    sanitized = TtsService(client=None, audio_dir=tmp_path)._sanitize_dynamic_voice_options(
        {"ai_adaptive_voice": adaptive, "speed": 2.5 if adaptive else 2.0, "temperature": 0.2 if adaptive else 0.3}
    )
    resolved = resolve_tts_options({"speed": 2.5, "temperature": 0.1, "ai_adaptive_voice": adaptive})
    if adaptive:
        assert sanitized["speed"] == sanitized["speed_factor"] == DYNAMIC_SPEED_MAX
        assert sanitized["temperature"] == DYNAMIC_TEMP_MIN
        assert (resolved["speed"], resolved["temperature"]) == (DYNAMIC_SPEED_MAX, DYNAMIC_TEMP_MIN)
    else:
        assert (sanitized["speed"], sanitized["temperature"]) == (2.0, 0.3)
        assert (resolved["speed"], resolved["temperature"]) == (2.5, 0.1)


def test_chat_request_ai_adaptive_voice_defaults_true():
    assert ChatRequest(prompt="测试").ai_adaptive_voice is True
    assert ChatRequest(prompt="测试", ai_adaptive_voice=False).ai_adaptive_voice is False


def _dynamic_chat_service(temp_db_path, mock_gpt_sovits, tmp_path):
    tts_service = TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=tmp_path)
    chat_service = ChatService(tts_service=tts_service, db_path=temp_db_path)
    adapter = MockDynamicLLMAdapter()

    async def _mock_adapter(*args, **kwargs):
        return (adapter, "mock-dynamic-model")

    chat_service._get_active_llm_adapter = _mock_adapter
    return chat_service, tts_service


@pytest.mark.usefixtures("configured_voice")
@pytest.mark.asyncio
async def test_stream_chat_dynamic_voice_enabled(temp_db_path, mock_gpt_sovits, tmp_path):
    chat_service, _ = _dynamic_chat_service(temp_db_path, mock_gpt_sovits, tmp_path)
    events = [ev async for ev in chat_service.stream_chat(
        prompt="今天去哪里玩？", session_id="sess-dynamic-1", ai_adaptive_voice=True,
        tts_options={"speed": 1.0, "temperature": 1.0},
    )]
    assert len([e for e in events if e["event"] == "audio_chunk"]) >= 1
    done_events = [e for e in events if e["event"] == "done"]
    assert len(done_events) == 1
    params = done_events[0]["data"]["tts_params"]
    assert (params["speed"], params["temperature"], params["emotion"]) == (1.25, 0.85, "tsundere")
    assert params["adaptive_enabled"] is True


@pytest.mark.usefixtures("configured_voice")
@pytest.mark.asyncio
async def test_stream_chat_dynamic_voice_disabled(temp_db_path, mock_gpt_sovits, tmp_path):
    chat_service, tts_service = _dynamic_chat_service(temp_db_path, mock_gpt_sovits, tmp_path)
    captured_chunk_options = []
    original_synth = tts_service.synthesize_to_file

    async def _spy_synth(text, options=None, **kwargs):
        captured_chunk_options.append(dict(options or {}))
        return await original_synth(text, options=options, **kwargs)

    tts_service.synthesize_to_file = _spy_synth
    events = [ev async for ev in chat_service.stream_chat(
        prompt="早安", session_id="sess-fixed-mode", ai_adaptive_voice=False,
        tts_options={"speed": 0.85, "temperature": 1.05},
    )]
    assert next(e for e in events if e["event"] == "done")["data"]["tts_params"]["adaptive_enabled"] is False
    # Fixed parameter mode keeps the user's sliders, not the LLM's speed=1.25.
    assert len(captured_chunk_options) >= 1
    for opt in captured_chunk_options:
        assert (opt.get("speed"), opt.get("temperature")) == (0.85, 1.05)


@pytest.mark.asyncio
async def test_api_chat_stream_forwards_ai_adaptive_voice(temp_db_path, mock_gpt_sovits, tmp_path):
    app = create_app()
    chat_service, _ = _dynamic_chat_service(temp_db_path, mock_gpt_sovits, tmp_path)
    set_chat_service(chat_service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as c:
        resp = await c.post("/api/chat/stream", json={
            "prompt": "你好", "session_id": "api-test-adaptive", "ai_adaptive_voice": True,
        })
        assert resp.status_code == 200
        assert "event: done" in resp.text
        assert '"adaptive_enabled": true' in resp.text


@pytest.mark.asyncio
async def test_prepare_messages_augments_legacy_prompt(temp_db_path, tmp_path):
    chat_service = ChatService(db_path=temp_db_path)
    async with get_db(temp_db_path) as conn:
        prof = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="LegacyTestChar",
            system_prompt='重要：你必须严格输出如下 JSON 格式，不要输出任何多余文字、不要加代码块标记：\n{"chinese": "显示给玩家的中文台词", "japanese": "对应的口语化日文台词"}\n要求：\n1. 角色口吻回复。',
            gpt_weights_path="dummy.ckpt",
            sovits_weights_path="dummy.pth",
            ref_audio_path="ref.wav",
            prompt_text="hello",
            is_default=True,
        ))
        await crud.set_active_voice_profile(conn, prof.id)
        messages = await chat_service._prepare_messages(conn, session_id="legacy-test-sess", user_prompt="你好")
    sys_msg = messages[0].content
    assert '"tts":' in sys_msg
    assert '"speed":' in sys_msg
    assert '"lines":' in sys_msg
    assert '"chinese"' not in sys_msg
    assert "要求：\n1. 角色口吻回复。" in sys_msg
