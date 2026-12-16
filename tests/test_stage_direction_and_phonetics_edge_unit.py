"""Edge-case unit tests for japanese_phonetics and stage_direction_emotion."""

from __future__ import annotations

import pytest

from galgame2voice.utils.japanese_phonetics import (
    clean_japanese_parentheses,
    extract_stage_directions_and_emotion,
    has_kana,
    has_vocal_text,
    is_chinese_voice_text,
    normalize_japanese_for_tts,
    strip_reasoning_tags,
    widen_halfwidth_katakana,
)
from galgame2voice.utils.stage_direction_emotion import (
    compile_ascii_emotion_pattern,
    has_affirmed_keyword,
    is_negated_tag,
)


class TestJapanesePhoneticsEdgeCases:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", ""),
            ("ｱｲｳｴｵ", "アイウエオ"),
            ("ｶﾞｷﾞｸﾞﾊﾟﾋﾟﾌﾟ", "ガギグパピプ"),
            ("テストｱｲｳ🌸", "テストアイウ🌸"),
        ],
    )
    def test_widen_halfwidth_katakana(self, text: str, expected: str) -> None:
        assert widen_halfwidth_katakana(text) == expected

    @pytest.mark.parametrize(
        ("text", "vocal", "kana", "zh_voice"),
        [
            (None, False, False, False),
            ("", False, False, False),
            ("🌸✨", False, False, False),
            ("！？…", False, False, False),
            ("你好世界", True, False, True),
            ("こんにちは", True, True, False),
            ("ｱｲｳ", True, True, False),
        ],
    )
    def test_vocal_kana_and_chinese_detection(
        self,
        text: str | None,
        vocal: bool,
        kana: bool,
        zh_voice: bool,
    ) -> None:
        assert has_vocal_text(text) is vocal
        assert has_kana(text) is kana
        assert is_chinese_voice_text(text) is zh_voice

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", ""),
            ("<think>internal</think>おはよう", "おはよう"),
            ("<think>unclosed", ""),
            ("普通テキスト", "普通テキスト"),
        ],
    )
    def test_strip_reasoning_tags(self, text: str, expected: str) -> None:
        assert strip_reasoning_tags(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", ""),
            ("🌸", "🌸"),
            ("（（笑））おはよう", "おはよう"),
            ("（そっと（小声で）話す）おはよう", "おはよう"),
            ("（待って）", "待って"),
            ("（少しだけでいいから、そばにいて）", "少しだけでいいから、そばにいて"),
            ("（ぼそっと）そうなんだ", "そうなんだ"),
            ("（真顔）了解", "了解"),
            ("(laughs softly) おはよう", "おはよう"),
            ("(she smiles) こんにちは", "こんにちは"),
        ],
    )
    def test_clean_japanese_parentheses(self, text: str, expected: str) -> None:
        assert clean_japanese_parentheses(text) == expected

    def test_extract_stage_directions_and_emotion(self) -> None:
        cleaned, emotion = extract_stage_directions_and_emotion("（微笑みながら）おはよう")
        assert cleaned == "おはよう"
        assert emotion is not None

        cleaned_neg, emotion_neg = extract_stage_directions_and_emotion("(not happy) ただいま")
        assert cleaned_neg == "not happy ただいま"
        assert emotion_neg is None

        cleaned_empty, emotion_empty = extract_stage_directions_and_emotion("")
        assert cleaned_empty == ""
        assert emotion_empty is None

    def test_normalize_japanese_for_tts_mixed_edge_cases(self) -> None:
        assert normalize_japanese_for_tts("") == ""
        assert normalize_japanese_for_tts("🌸") == ""
        result = normalize_japanese_for_tts("（微笑）「ｱｲｳ」1,000円 50%〜")
        assert "1000円" in result
        assert "50パーセント" in result
        assert "アイウ" in result
        assert "「" not in result
        assert "微笑" not in result


class TestStageDirectionEmotionEdgeCases:
    @pytest.mark.parametrize(
        ("text", "keyword", "expected"),
        [
            ("不开心", "开心", False),
            ("一点也不高兴", "高兴", False),
            ("不用难过", "难过", False),
            ("别说对不起", "对不起", False),
            ("嬉しくない", "嬉しい", False),
            ("悲しまないで", "悲し", False),
            ("怒ってない", "怒", False),
            ("泣くもんか", "泣く", False),
            ("泣くな", "泣く", False),
            ("笑うなよ", "笑", False),
            ("寂しいな", "寂しい", True),
            ("苦笑した", "笑", False),
            ("特別に", "別に", False),
            ("別にいいけど", "別に", True),
            ("辛いカレー", "辛い", False),
            ("笑わせないで", "笑", False),
            ("来たばかり", "ばか", False),
            ("やった！", "やった", True),
            ("宿題やった？", "やった", False),
            ("讨厌啦~", "讨厌", True),
            ("我最讨厌虫子了", "讨厌", False),
        ],
    )
    def test_has_affirmed_keyword(self, text: str, keyword: str, expected: bool) -> None:
        assert has_affirmed_keyword(text, keyword) is expected

    @pytest.mark.parametrize(
        ("candidate", "keyword", "expected"),
        [
            ("(not happy)", "happy", True),
            ("(no longer sad)", "sad", True),
            ("(unhappy)", "happy", True),
            ("(very happy)", "happy", False),
            ("（不开心）", "开心", True),
            ("（嬉しくない）", "嬉しい", True),
            ("（嬉しい）", "嬉しい", False),
        ],
    )
    def test_is_negated_tag(self, candidate: str, keyword: str, expected: bool) -> None:
        assert is_negated_tag(candidate, keyword) is expected

    def test_compile_ascii_emotion_pattern(self) -> None:
        pat = compile_ascii_emotion_pattern("laugh")
        assert pat.search("she laughs") is not None
        assert pat.search("laughing") is not None
        assert pat.search("laughed") is not None
        assert pat.search("slaughter") is None
