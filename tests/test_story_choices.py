"""Tests for interactive story branch choices (StoryEventRule.choices, LLM choices extraction, and SSE done)."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct
from unittest.mock import AsyncMock
import wave

from pydantic import ValidationError
import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, LLMResponse, TestResult
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig, StoryEventRule
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.chat_pipelines.context_builder import (
    build_chat_context,
    clear_acting_menu_cache,
    clear_story_event_history,
)
from galgame2voice.services.chat_pipelines.line_scanner import LineScanner
from galgame2voice.services.chat_pipelines.reply_contract import (
    extract_reply_choices,
    normalize_reply_choices,
    render_lines_contract,
)
from galgame2voice.services.chat_pipelines.stream_persist_policy import build_completion_done_event
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.services.tts_service import TtsService

CHAR_NAME = "澄川栞"


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * n_frames)


def _create_choice_pack(chars_dir: Path, story_events: list[dict]) -> Path:
    pack_dir = chars_dir / "shiori_choices"
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav")
    manifest = {
        "id": "shiori_choices",
        "name": CHAR_NAME,
        "aliases": [],
        "default_emotion": "gentle",
        "system_prompt": f"你是{CHAR_NAME}。",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは、今日はいい天気ですね。",
                "lang": "ja",
            }
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    behavior = {"version": "1.0", "story_events": story_events}
    (pack_dir / "behavior.json").write_text(json.dumps(behavior, ensure_ascii=False), encoding="utf-8")
    return pack_dir


def _insert_voice_profile(db_path: Path, ref_audio: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, "
            "ref_audio_path, prompt_text, is_default) VALUES (1, ?, 'a.ckpt', 'a.pth', ?, 'テスト', 1);",
            (CHAR_NAME, str(ref_audio)),
        )


class _ScriptedStreamingAdapter(BaseLLMAdapter):
    def __init__(self, reply_text: str, chunk_size: int = 18) -> None:
        super().__init__(api_key="sk-scripted", base_url="http://mock-llm")
        self._chunks = [reply_text[i : i + chunk_size] for i in range(0, len(reply_text), chunk_size)]

    async def chat(self, messages: list[ChatMessage], model: str, **kwargs) -> LLMResponse:
        return LLMResponse(content="".join(self._chunks))

    async def stream_chat(self, messages: list[ChatMessage], model: str, **kwargs):
        for chunk in self._chunks:
            yield chunk

    async def test_connection(self, model: str | None = None) -> TestResult:
        return TestResult(success=True, message="ok", latency_ms=1.0)

    async def list_models(self) -> list[str]:
        return ["mock-model"]


@pytest.fixture(autouse=True)
def _reset_caches():
    clear_behavior_cache()
    clear_acting_menu_cache()
    clear_story_event_history()
    CharacterManager.reset_instance()
    yield
    clear_behavior_cache()
    clear_acting_menu_cache()
    clear_story_event_history()
    CharacterManager.reset_instance()


class TestStoryEventChoicesSchema:
    def test_choices_omitted_or_none_defaults_to_empty_list(self):
        cfg = CharacterBehaviorConfig.model_validate(
            {
                "version": "1.0",
                "story_events": [
                    {"id": "ev_legacy", "title": "旧版事件", "prompt_hint": "保持原有行为。"},
                    {"id": "ev_none", "title": "空选项", "prompt_hint": "无选项。", "choices": None},
                ],
            }
        )
        assert cfg.story_events[0].choices == []
        assert cfg.story_events[1].choices == []

    def test_choices_strips_blanks_dedupes_preserves_order_and_caps_at_four(self):
        rule = StoryEventRule.model_validate(
            {
                "id": "ev_branch",
                "title": "海边分岔",
                "prompt_hint": "询问接下来的去向。",
                "choices": [
                    "  答应一起去  ",
                    "   ",
                    "先问问原因",
                    "答应一起去",
                    "去防波堤散步",
                    "去旧书店看看",
                    "第五个选项会被截断",
                ],
            }
        )
        assert rule.choices == ["答应一起去", "先问问原因", "去防波堤散步", "去旧书店看看"]

    def test_single_choice_is_allowed_and_80_char_boundary_is_enforced(self):
        exact_80 = "选" * 80
        rule = StoryEventRule.model_validate(
            {
                "id": "ev_exact",
                "title": "边界长度",
                "prompt_hint": "边界测试。",
                "choices": [f"  {exact_80}  "],
            }
        )
        assert rule.choices == [exact_80]

        with pytest.raises(ValidationError):
            StoryEventRule.model_validate(
                {
                    "id": "ev_too_long",
                    "title": "超长选项",
                    "prompt_hint": "边界测试。",
                    "choices": ["答应一起去", "x" * 81],
                }
            )

    @pytest.mark.parametrize(
        "bad_choices",
        [
            "答应一起去",
            123,
            ["答应一起去", 42],
            ["答应一起去", True],
            ["答应一起去", None],
            ["一", "二", "三", "四", "x" * 81],
        ],
    )
    def test_invalid_choices_types_and_overlong_entries_rejected(self, bad_choices):
        with pytest.raises(ValidationError):
            StoryEventRule.model_validate(
                {
                    "id": "ev_bad",
                    "title": "非法选项",
                    "prompt_hint": "非法输入。",
                    "choices": bad_choices,
                }
            )


class TestExtractReplyChoices:
    def test_extracts_valid_choices_from_plain_and_fenced_json(self):
        plain = json.dumps(
            {
                "lines": [{"zh": "要一起去海边吗？", "ja": "海に行こうか？", "emotion": "happy", "act": {}}],
                "choices": ["  答应一起去 ", "先问问原因", "答应一起去", "   ", "改天再去", "去喝红茶", "超出上限"],
            },
            ensure_ascii=False,
        )
        assert extract_reply_choices(plain) == ["答应一起去", "先问问原因", "改天再去", "去喝红茶"]

        fenced = f'好的，回复如下：\n```json\n{plain}\n```\n'
        assert extract_reply_choices(fenced) == ["答应一起去", "先问问原因", "改天再去", "去喝红茶"]

    def test_strips_thinking_blocks_and_orphan_close_tags(self):
        with_think = (
            '<think>考虑给 {"choices": ["思考草稿1", "思考草稿2"]} 还是别的</think>\n'
            '{"lines": [{"zh": "选一个吧。", "ja": "選んでね。", "emotion": "gentle", "act": {}}], '
            '"choices": ["向左走", "向右走"]}'
        )
        assert extract_reply_choices(with_think) == ["向左走", "向右走"]

        orphan_close = (
            '先想一下 {"choices": ["旧选项1", "旧选项2"]}</think>'
            '{"choices": ["最终选项A", "最终选项B"], "lines": [{"zh": "好。", "ja": "はい。", "emotion": "gentle"}]}'
        )
        assert extract_reply_choices(orphan_close) == ["最终选项A", "最终选项B"]

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "普通纯文本回复",
            '{"lines": [{"zh": "你好", "ja": "こんにちは", "emotion": "gentle"}]}',
            '{"lines": [], "choices": ["只有一个选项"]}',
            '{"lines": [], "choices": ["重复", "  重复  ", ""]}',
            '{"lines": [], "choices": "不是列表"}',
            '{"lines": [], "choices": [1, null, {"a": 1}, "仅一条有效"]}',
            '{"lines": [], "choices": ["有效项", "' + "超" * 81 + '"]}',
            '["not", "an", "object"]',
            '{"lines": [{"zh": "截断了"',
        ],
    )
    def test_invalid_malformed_or_fewer_than_two_returns_empty_without_raising(self, raw):
        assert extract_reply_choices(raw) == []

    def test_normalize_handles_newlines_and_non_list_inputs(self):
        assert normalize_reply_choices(["第一行\n补充", "第二\t项"]) == ["第一行 补充", "第二 项"]
        assert normalize_reply_choices(None) == []
        assert normalize_reply_choices(["仅一条"]) == []
        assert normalize_reply_choices(["a", "b"], max_choices=1) == []
        assert normalize_reply_choices(["a", "b"], max_chars=0) == []

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "lines": [{"zh": "要一起去吗？", "ja": "一緒に行く？", "emotion": "happy", "act": {}}],
                "choices": ["答应一起去", "先问问原因"],
            },
            {
                "choices": ["答应一起去", "先问问原因"],
                "lines": [{"zh": "要一起去吗？", "ja": "一緒に行く？", "emotion": "happy", "act": {}}],
            },
        ],
    )
    def test_top_level_choices_does_not_disrupt_line_scanner_or_streaming_parser(self, payload):
        raw = json.dumps(payload, ensure_ascii=False)
        scanner = LineScanner()
        parser = StreamingBilingualParser()
        lines = scanner.feed(raw)
        result = scanner.finish()
        parser.feed_chunk(raw)
        full_ch, full_ja, _ = parser.finalize()
        assert result.format == "lines"
        assert result.truncated is False
        assert parser.lines_truncated is False
        assert len(lines) == 1 and lines[0].zh == "要一起去吗？"
        assert full_ch == "要一起去吗？" and full_ja == "一緒に行く？"
        assert extract_reply_choices(parser.buffer) == ["答应一起去", "先问问原因"]

    def test_render_lines_contract_mentions_optional_choices(self):
        contract = render_lines_contract(None)
        assert "choices 可省略" in contract
        assert '["答应一起去", "先问问原因"]' in contract


class TestBuildCompletionDoneEventChoices:
    @staticmethod
    def _done(**overrides):
        params = {
            "full_chinese": "你好。",
            "full_japanese": "こんにちは。",
            "final_lines": [{"index": 0, "zh": "你好。", "ja": "こんにちは。", "emotion": "gentle", "act": {}}],
            "reply_format": "lines",
            "final_emotion": "gentle",
            "affection": {"score": 10},
            "metrics": {},
            "total_audio_url": "",
            "chunks": [],
            "latency_ms": 50,
            "tts_params": None,
            "persisted_message_id": 1,
            "telemetry": {},
            "cancel_flagged": False,
            "has_meaningful_content": True,
            "lines_truncated": False,
        }
        params.update(overrides)
        return build_completion_done_event(**params)

    @pytest.mark.parametrize("choices", [None, [], ["单个选项"], ["  ", "唯一有效"]])
    def test_omits_choices_when_missing_or_fewer_than_two(self, choices):
        done = self._done(choices=choices)
        assert "choices" not in done["data"]

    def test_includes_choices_when_at_least_two_and_compacts_story_event(self):
        done = self._done(
            story_event={"id": "ev_sea", "title": "海边约定", "choices": ["选项A", "选项B"]},
            choices=["选项A", "选项B"],
        )
        assert done["data"]["story_event"] == {"id": "ev_sea", "title": "海边约定"}
        assert done["data"]["choices"] == ["选项A", "选项B"]


class TestContextBuilderAndEndToEndChoices:
    async def test_context_builder_attaches_choices_only_when_at_least_two(self, isolate_test_database, tmp_path):
        pack = _create_choice_pack(
            tmp_path / "characters",
            [
                {
                    "id": "ev_with_choices",
                    "title": "防波堤分岔",
                    "min_level": 1,
                    "keywords": ["防波堤"],
                    "prompt_hint": "询问对方想去哪边走。",
                    "once": True,
                    "choices": ["去灯塔看看", "留在堤岸吹风"],
                },
                {
                    "id": "ev_single_choice",
                    "title": "单选项事件",
                    "min_level": 1,
                    "keywords": ["单选"],
                    "prompt_hint": "普通日常。",
                    "once": False,
                    "choices": ["只有一个"],
                },
            ],
        )
        CharacterManager.get_instance(tmp_path / "characters").discover_characters()
        _insert_voice_profile(isolate_test_database, pack / "refs" / "gentle.wav")

        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(conn, session_id="s_ctx", user_id="u_ctx", voice_profile_id=1)
            ctx_branch = await build_chat_context(
                conn=conn,
                session_id="s_ctx",
                user_prompt="我们去防波堤吧",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=MemoryService(db_path=isolate_test_database),
            )
            assert ctx_branch.story_event == {
                "id": "ev_with_choices",
                "title": "防波堤分岔",
                "choices": ["去灯塔看看", "留在堤岸吹风"],
            }

            ctx_single = await build_chat_context(
                conn=conn,
                session_id="s_ctx",
                user_prompt="试试单选",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=None,
            )
            assert ctx_single.story_event == {"id": "ev_single_choice", "title": "单选项事件"}

    async def test_stream_chat_end_to_end_choice_precedence_and_omission(
        self, isolate_test_database, tmp_path, mock_gpt_sovits
    ):
        pack = _create_choice_pack(
            tmp_path / "characters",
            [
                {
                    "id": "ev_authored_branch",
                    "title": "海风旧书签",
                    "min_level": 2,
                    "keywords": ["书签"],
                    "prompt_hint": "拿出押花书签并抛出选择。",
                    "once": True,
                    "choices": ["接过书签细看", "聊起初次相遇"],
                },
                {
                    "id": "ev_no_choices",
                    "title": "晚霞微风",
                    "min_level": 2,
                    "keywords": ["晚霞"],
                    "prompt_hint": "一起看海边晚霞。",
                    "once": True,
                },
            ],
        )
        CharacterManager.get_instance(tmp_path / "characters").discover_characters()
        _insert_voice_profile(isolate_test_database, pack / "refs" / "gentle.wav")
        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(conn, session_id="s_e2e_choices", user_id="u_e2e_choices", voice_profile_id=1)
            await crud.update_character_affection(
                conn,
                user_id="u_e2e_choices",
                character_id=1,
                updates=CharacterAffectionUpdate(affection_score=30),
            )

        audio_dir = tmp_path / "audio"
        audio_dir.mkdir()
        service = ChatService(
            tts_service=TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=audio_dir),
            db_path=isolate_test_database,
        )
        service._extract_memory_safe = AsyncMock()
        current_reply = {"text": ""}

        async def _adapter(*args, **kwargs):
            return _ScriptedStreamingAdapter(current_reply["text"]), "mock-model"

        service._get_active_llm_adapter = _adapter

        async def _run_turn(prompt: str, reply_obj: dict) -> dict:
            current_reply["text"] = json.dumps(reply_obj, ensure_ascii=False)
            events = [
                ev
                async for ev in service.stream_chat(
                    prompt=prompt,
                    session_id="s_e2e_choices",
                    character_name=CHAR_NAME,
                )
            ]
            errors = [ev for ev in events if ev["event"] == "error"]
            assert not errors, errors
            return next(ev["data"] for ev in events if ev["event"] == "done")

        try:
            # (a) Normal reply without choices omits done.choices
            done_plain = await _run_turn(
                "今天天气不错呢",
                {"lines": [{"zh": "嗯，海风很舒服。", "ja": "うん、海風が気持ちいいね。", "emotion": "gentle", "act": {}}]},
            )
            assert done_plain["truncated"] is False
            assert "choices" not in done_plain
            assert "story_event" not in done_plain

            # (b) LLM JSON with top-level choices emits done.choices
            done_llm = await _run_turn(
                "放学后去哪里好呢",
                {
                    "lines": [{"zh": "要去海边还是旧书店呢？", "ja": "海と古本屋、どっちにする？", "emotion": "happy", "act": {}}],
                    "choices": ["去海边散步", "去旧书店逛逛"],
                },
            )
            assert done_llm["truncated"] is False
            assert "story_event" not in done_llm
            assert done_llm["choices"] == ["去海边散步", "去旧书店逛逛"]

            # (c) Triggered StoryEventRule with authored choices overrides LLM choices, keeping done.story_event compact
            done_authored = await _run_turn(
                "那枚书签还在吗",
                {
                    "lines": [{"zh": "一直夹在诗集里呢。", "ja": "ずっと詩集に挟んであるよ。", "emotion": "shy", "act": {}}],
                    "choices": ["模型生成的选项A", "模型生成的选项B"],
                },
            )
            assert done_authored["truncated"] is False
            assert done_authored["story_event"] == {"id": "ev_authored_branch", "title": "海风旧书签"}
            assert done_authored["choices"] == ["接过书签细看", "聊起初次相遇"]

            # (d) Triggered StoryEventRule without choices still falls back to LLM choices
            done_story_fallback = await _run_turn(
                "看那片晚霞",
                {
                    "lines": [{"zh": "今晚的晚霞真温柔。", "ja": "今夜の夕焼け、優しい色だね。", "emotion": "gentle", "act": {}}],
                    "choices": ["多看一会儿", "去买热饮"],
                },
            )
            assert done_story_fallback["truncated"] is False
            assert done_story_fallback["story_event"] == {"id": "ev_no_choices", "title": "晚霞微风"}
            assert done_story_fallback["choices"] == ["多看一会儿", "去买热饮"]
        finally:
            await service.aclose()
