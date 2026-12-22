"""Unit tests for galgame2voice.services.chat_pipelines.line_validation."""

from __future__ import annotations

import pytest

from galgame2voice.services.chat_pipelines.line_validation import (
    ScannedLine,
    aggregate,
    show_asterisk_actions,
    strip_speaker_label,
    validate_line,
)


class TestTextNormalization:
    def test_show_asterisk_actions_and_ambiguous_asterisks(self) -> None:
        assert show_asterisk_actions("*脸红* 那个……") == "（脸红） 那个……"
        assert show_asterisk_actions("*真的* 没问题") == "真的 没问题"
        # Ambiguous alnum*alnum* spans must remain untouched.
        assert show_asterisk_actions("a*b*c") == "a*b*c"


class TestValidateLine:
    def test_drops_non_dict_and_empty_lines(self) -> None:
        line, issues = validate_line("not-a-dict", ordinal=2)
        assert line is None
        assert issues == ["non-object element at ordinal 2 skipped: str"]

        line, issues = validate_line({"zh": "   ", "ja": None, "emotion": "happy"})
        assert line is None
        assert issues == ["both zh and ja are empty"]

    def test_accepts_legacy_keys_caps_length_and_strips_leading_tag(self) -> None:
        long_zh = "【害羞】" + "**真的** " + ("啊" * 2005)
        line, issues = validate_line(
            {"chinese": long_zh, "japanese": "あの……", "emotion": "invalid_emo"},
            ordinal=3,
        )
        assert line is not None
        assert line.ordinal == 3
        assert line.zh.startswith("真的 ")
        assert len(line.zh) == 1996
        assert line.ja == "あの……"
        assert line.emotion == "shy"
        assert any("exceeds 2000 characters" in item for item in issues)
        assert any("invalid or missing emotion" in item for item in issues)

    def test_non_string_fields_and_emotion_alias(self) -> None:
        line, issues = validate_line({"zh": 123, "ja": "おはよう", "emotion": "生气"})
        assert line is not None
        assert line.zh == ""
        assert line.ja == "おはよう"
        assert line.emotion == "angry"
        assert "zh must be a string, got int" in issues

    def test_act_validation_valid_and_invalid_entries(self) -> None:
        line, issues = validate_line(
            {
                "zh": "你好",
                "ja": "こんにちは",
                "emotion": "gentle",
                "act": {
                    "face": "smile_1",
                    "pose": "bad/pose",
                    "motion": "Head_Shake",
                    "move": "close-up",
                    "fx": ["heart"],
                    "blush": "true",
                    "scene": "room/night_1",
                    "outfit": "casual",
                    "unknown": 1,
                },
            }
        )
        assert line is not None
        assert line.act == {
            "face": "smile_1",
            "motion": "head-shake",
            "move": "closeup",
            "fx": "heart",
            "blush": True,
            "scene": "room/night_1",
        }
        assert "invalid act pose: 'bad/pose'" in issues
        assert "act outfit is rejected" in issues
        assert "rejected act key: 'unknown'" in issues

    def test_act_non_dict_and_empty_list_move_rejected(self) -> None:
        line, issues = validate_line(
            {"zh": "hi", "ja": "", "emotion": "cool", "act": ["not", "a", "dict"]}
        )
        assert line is not None
        assert line.act == {}
        assert "act must be a dict, got list" in issues

        line2, issues2 = validate_line(
            {"zh": "hi", "ja": "", "emotion": "cool", "act": {"motion": [], "move": []}}
        )
        assert line2 is not None
        assert line2.act == {"motion": None}
        assert "invalid act move: None" in issues2


class TestAggregateAndSpeakerLabel:
    def test_aggregate_joins_lines(self) -> None:
        lines = [
            ScannedLine(ordinal=0, zh="你好，", ja="こんにちは、", emotion="gentle", act={}),
            ScannedLine(ordinal=1, zh="今天见。", ja="またね。", emotion="happy", act={}),
        ]
        assert aggregate(lines) == ("你好，今天见。", "こんにちは、またね。")

    @pytest.mark.parametrize(
        ("zh", "ja", "name", "expected"),
        [
            ("芳乃：早上好", "ムラサメ：おはよう", "芳乃", ("早上好", "おはよう")),
            ("【芳乃】早上好", "[芳乃]：おはよう", "芳乃", ("早上好", "おはよう")),
            ("早上好", "ムラサメ：おはよう", "芳乃", ("早上好", "ムラサメ：おはよう")),
            ("12:30 出发", "12:30 出発", "芳乃", ("12:30 出发", "12:30 出発")),
            ("芳乃：", "ムラサメ：", "芳乃", ("芳乃：", "ムラサメ：")),
            ("芳乃：早上好", "おはよう", "", ("芳乃：早上好", "おはよう")),
        ],
    )
    def test_strip_speaker_label(
        self, zh: str, ja: str, name: str, expected: tuple[str, str]
    ) -> None:
        assert strip_speaker_label(zh, ja, name) == expected


def test_acting_written_next_to_act_is_read():
    line, _ = validate_line({"zh": "嗯", "emotion": "happy", "face": "微笑", "pose": "a", "motion": "Nod", "scene": "公园"})
    assert line.act == {"face": "微笑", "pose": "a", "motion": "nod"}
    line, _ = validate_line({"zh": "嗯", "emotion": "happy", "act": {"face": "生气"}, "face": "微笑"})
    assert line.act == {"face": "生气"}
