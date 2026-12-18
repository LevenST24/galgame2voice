"""Deep boundary and invariant tests for line_validation, line_builder, and stream_affection."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from galgame2voice.services.chat_pipelines.line_builder import (
    build_lines,
    make_line,
    split_chinese_sentences,
    split_overlong_text,
)
from galgame2voice.services.chat_pipelines.line_validation import (
    EMOTIONS,
    ScannedLine,
    aggregate,
    show_asterisk_actions,
    strip_speaker_label,
    validate_line,
)
from galgame2voice.services.chat_pipelines.stream_affection import TurnAffectionSettler


# ---------------------------------------------------------------------------
# line_validation.py
# ---------------------------------------------------------------------------


class TestValidateLineBoundaries:
    @pytest.mark.parametrize("bad_obj", [None, 42, "hello", ["a"], True])
    def test_non_dict_element_is_dropped_with_issue(self, bad_obj):
        line, issues = validate_line(bad_obj, ordinal=3)
        assert line is None
        assert len(issues) == 1
        assert "ordinal 3" in issues[0]
        assert type(bad_obj).__name__ in issues[0]

    def test_empty_or_whitespace_both_languages_dropped(self):
        line, issues = validate_line({"zh": "   ", "ja": "\t\n"}, ordinal=0)
        assert line is None
        assert "both zh and ja are empty" in issues

    def test_non_string_fields_recorded_and_dropped_if_empty(self):
        line, issues = validate_line({"zh": 123, "ja": ["x"]}, ordinal=1)
        assert line is None
        assert any("zh must be a string, got int" in i for i in issues)
        assert any("ja must be a string, got list" in i for i in issues)
        assert "both zh and ja are empty" in issues

    def test_legacy_chinese_and_japanese_keys_supported(self):
        line, issues = validate_line(
            {"chinese": "早上好", "japanese": "おはよう", "emotion": "happy"},
            ordinal=2,
        )
        assert line is not None
        assert line.ordinal == 2
        assert line.zh == "早上好"
        assert line.ja == "おはよう"
        assert line.emotion == "happy"
        assert issues == []

    def test_text_exceeding_max_length_is_capped(self):
        long_zh = "あ" * 2500
        long_ja = "い" * 2001
        line, issues = validate_line({"zh": long_zh, "ja": long_ja, "emotion": "gentle"})
        assert line is not None
        assert len(line.zh) == 2000
        assert len(line.ja) == 2000
        assert any("zh exceeds 2000 characters" in i for i in issues)
        assert any("ja exceeds 2000 characters" in i for i in issues)

    def test_markdown_bold_and_asterisk_actions_normalized(self):
        raw = "**真的**吗？*脸红* *真的*"
        line, _ = validate_line({"zh": raw, "ja": "**本当**？*照れ*", "emotion": "shy"})
        assert line is not None
        assert "**" not in line.zh
        assert "真的" in line.zh
        assert "（脸红）" in line.zh
        assert "本当" in line.ja
        assert "（照れ）" in line.ja

    def test_ambiguous_alnum_asterisk_spans_preserved(self):
        assert show_asterisk_actions("a*b*c") == "a*b*c"

    def test_leading_emotion_tag_stripped_and_used_as_fallback(self):
        line, issues = validate_line({"zh": "【害羞】别看我", "ja": "見ないで"})
        assert line is not None
        assert line.zh == "别看我"
        assert line.emotion == "shy"
        assert any("invalid or missing emotion" in i for i in issues)

    @pytest.mark.parametrize("emo", EMOTIONS)
    def test_all_valid_emotions_accepted_case_insensitive(self, emo):
        line, issues = validate_line({"zh": "你好", "ja": "こんにちは", "emotion": f"  {emo.upper()}  "})
        assert line is not None
        assert line.emotion == emo
        assert issues == []

    def test_emotion_aliases_mapped(self):
        line, issues = validate_line({"zh": "哼", "ja": "ふん", "emotion": "生气"})
        assert line is not None
        assert line.emotion == "angry"
        assert issues == []

    def test_act_validation_valid_and_invalid_entries(self):
        line, issues = validate_line(
            {
                "zh": "你好",
                "ja": "こんにちは",
                "emotion": "happy",
                "act": {
                    "face": "smile_01",
                    "pose": "bad/pose",
                    "motion": "Head_Shake",
                    "move": "close-up",
                    "fx": ["heart"],
                    "blush": "true",
                    "scene": "room/night_01",
                    "outfit": "maid",
                    "unknown_key": 123,
                },
            }
        )
        assert line is not None
        assert line.act == {
            "face": "smile_01",
            "motion": "head-shake",
            "move": "closeup",
            "fx": "heart",
            "blush": True,
            "scene": "room/night_01",
        }
        assert any("invalid act pose" in i for i in issues)
        assert "act outfit is rejected" in issues
        assert any("rejected act key: 'unknown_key'" in i for i in issues)

    def test_act_none_and_non_dict(self):
        line1, issues1 = validate_line({"zh": "hi", "ja": "hi", "emotion": "cool", "act": None})
        assert line1 is not None and line1.act == {} and issues1 == []

        line2, issues2 = validate_line({"zh": "hi", "ja": "hi", "emotion": "cool", "act": "bad"})
        assert line2 is not None and line2.act == {}
        assert any("act must be a dict, got str" in i for i in issues2)

    def test_aggregate_joins_lines(self):
        lines = [
            ScannedLine(0, "一。", "1。", "gentle", {}),
            ScannedLine(1, "二。", "2。", "happy", {}),
        ]
        assert aggregate(lines) == ("一。二。", "1。2。")


class TestStripSpeakerLabel:
    def test_strips_exact_name_in_various_brackets(self):
        assert strip_speaker_label("芳乃：早上好", "芳乃：おはよう", "芳乃") == ("早上好", "おはよう")
        assert strip_speaker_label("【芳乃】早上好", "[芳乃]: おはよう", "芳乃") == ("早上好", "おはよう")

    def test_strips_kana_label_on_ja_when_zh_had_name(self):
        zh, ja = strip_speaker_label("丛雨：你好", "ムラサメ：こんにちは", "丛雨")
        assert zh == "你好"
        assert ja == "こんにちは"

    def test_does_not_strip_when_name_empty_or_rest_empty(self):
        assert strip_speaker_label("芳乃：早上好", "おはよう", "") == ("芳乃：早上好", "おはよう")
        assert strip_speaker_label("芳乃：", "おはよう", "芳乃") == ("芳乃：", "おはよう")

    def test_does_not_strip_time_or_url_like_prefix(self):
        zh, ja = strip_speaker_label("丛雨：现在是 12:30", "12:30です", "丛雨")
        assert zh == "现在是 12:30"
        assert ja == "12:30です"


# ---------------------------------------------------------------------------
# line_builder.py
# ---------------------------------------------------------------------------


class TestLineBuilderBoundaries:
    def test_split_overlong_text_invalid_max_length_raises(self):
        with pytest.raises(ValueError, match="positive"):
            split_overlong_text("abc", max_length=0)

    def test_split_overlong_text_empty_and_under_limit(self):
        assert split_overlong_text("", max_length=10) == []
        assert split_overlong_text("hello", max_length=10) == ["hello"]

    def test_split_overlong_text_prefers_terminal_then_comma_then_hard(self):
        text = "第一句。第二句，第三句"
        parts = split_overlong_text(text, max_length=6)
        assert parts == ["第一句。", "第二句，", "第三句"]
        assert "".join(parts) == text

        hard = split_overlong_text("abcdefghij", max_length=4)
        assert hard == ["abcd", "efgh", "ij"]

    def test_split_chinese_sentences_keeps_nested_quotes_and_closing_marks(self):
        text = "她说：「别走！真的吗？」\n我点头。”"
        sentences = split_chinese_sentences(text)
        assert sentences == ["她说：「别走！真的吗？」", "我点头。”"]

    def test_make_line_with_audio_and_emotion_precedence(self):
        line = make_line(0, "你好", "おはよう", emotion="cool", with_audio=True)
        assert line["index"] == 0
        assert line["audio"] == {"status": "skipped", "chunks": []}
        assert line["act"] == {}

        line_no_audio = make_line(1, "你好", "おはよう", emotion="cool", with_audio=False)
        assert "audio" not in line_no_audio

    def test_build_lines_only_chinese_or_only_japanese(self):
        zh_only = build_lines("第一句。第二句！", "")
        assert len(zh_only) == 2
        assert all(line["ja"] == "" for line in zh_only)

        ja_only = build_lines("", "おはよう。元気？")
        assert len(ja_only) == 2
        assert all(line["zh"] == "" for line in ja_only)

    def test_build_lines_tail_merge_when_counts_differ(self):
        lines = build_lines("第一句。第二句。第三句。", "一つ目。二つ目。")
        assert len(lines) == 2
        assert lines[0]["zh"] == "第一句。"
        assert lines[0]["ja"] == "一つ目。"
        assert lines[1]["zh"] == "第二句。第三句。"
        assert lines[1]["ja"] == "二つ目。"


# ---------------------------------------------------------------------------
# stream_affection.py
# ---------------------------------------------------------------------------


class TestTurnAffectionSettler:
    @pytest.mark.asyncio
    async def test_settle_success_passes_behavior_when_present_and_updates_emotion(self):
        service = MagicMock()
        service.handle_turn_affection = AsyncMock(
            return_value={"emotion": "happy", "delta": 2, "affection": 12}
        )
        settler = TurnAffectionSettler(
            affection_service=service,
            user_id="u1",
            character_id=7,
            user_text="hi",
            character_name="Murasame",
            behavior_config={"cap": 5},
        )

        result, emotion = await settler.settle("hello", "gentle")
        assert result["delta"] == 2
        assert emotion == "happy"
        call_kwargs = service.handle_turn_affection.await_args.kwargs
        assert call_kwargs["behavior"] == {"cap": 5}
        assert call_kwargs["explicit_emotion"] == "gentle"

    @pytest.mark.asyncio
    async def test_settle_failure_returns_fallback_payload(self):
        service = MagicMock()
        service.handle_turn_affection = AsyncMock(side_effect=RuntimeError("db down"))
        settler = TurnAffectionSettler(
            affection_service=service,
            user_id="u1",
            character_id=7,
            user_text="hi",
            character_name="Murasame",
        )

        with patch(
            "galgame2voice.services.chat_pipelines.stream_affection.AffectionService.get_fallback_payload",
            return_value={"emotion": "sad", "delta": 0},
        ) as mock_fb:
            result, emotion = await settler.settle("hello", "sad")

        mock_fb.assert_called_once_with("sad")
        assert result == {"emotion": "sad", "delta": 0}
        assert emotion == "sad"

    @pytest.mark.asyncio
    async def test_hold_kept_reply_settles_once_and_clears(self):
        service = MagicMock()
        service.handle_turn_affection = AsyncMock(return_value={"emotion": "gentle"})
        settler = TurnAffectionSettler(
            affection_service=service,
            user_id="u1",
            character_id=None,
            user_text="hi",
            character_name="Murasame",
        )

        settler.hold_kept_reply("谢谢", "ありがとう")
        await settler.settle_held_reply("gentle")
        await settler.settle_held_reply("gentle")

        assert service.handle_turn_affection.await_count == 1
