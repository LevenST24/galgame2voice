"""
Unit and property tests for LineScanner and validate_line.
Verifies chunking invariance, early emission, and all required fixtures.
"""

from __future__ import annotations

import json
import random

import pytest

from galgame2voice.services.chat_pipelines.line_scanner import (
    EMOTIONS,
    FX,
    MOTIONS,
    LineScanner,
    ScannedLine,
    repair_line_quotes,
    validate_line,
)

def _line(zh: str, ja: str, emotion: str | None = None, act: dict | None = None) -> dict:
    item: dict = {"zh": zh, "ja": ja}
    if emotion is not None:
        item["emotion"] = emotion
    if act is not None:
        item["act"] = act
    return item


def _lines_fixture(
    *lines,
    tts: dict | None = None,
    tts_after: bool = False,
    ensure_ascii: bool = True,
    prefix: str = "",
    suffix: str = "",
) -> str:
    payload: dict = {}
    if tts is not None and not tts_after:
        payload["tts"] = tts
    payload["lines"] = list(lines)
    if tts is not None and tts_after:
        payload["tts"] = tts
    return prefix + json.dumps(payload, ensure_ascii=ensure_ascii) + suffix


def _scan_fixture(name: str):
    scanner = LineScanner()
    lines = scanner.feed(FIXTURES[name])
    return lines, scanner.finish()


FIXTURES: dict[str, str] = {
    "normal": _lines_fixture(
        _line("你好呀，指挥官！", "こんにちは、指揮官！", "gentle", {"face": "smile", "pose": "b", "motion": "nod", "blush": False, "fx": None}),
        _line("今天天气真好呢。", "今日はいい天気ですね。", "happy", {"face": "happy", "pose": "a", "motion": "bounce", "blush": True, "fx": "sparkle"}),
        tts={"speed": 1.05, "temp": 0.95, "emotion": "gentle"},
    ),
    "fenced": _lines_fixture(
        _line("测试围栏", "フェンスのテスト", "happy", {"face": "smile"}),
        tts={"speed": 1.0, "temp": 1.0, "emotion": "happy"},
        prefix="```json\n",
        suffix="\n```",
    ),
    "preamble": _lines_fixture(
        _line("有前导文字的回复", "前置きのある返信", "cool", {"face": "neutral"}),
        tts={"speed": 0.9, "temp": 1.0, "emotion": "cool"},
        prefix="好的，这是为你准备的回复内容：\n```json\n",
        suffix="\n```",
    ),
    "tts_after_lines": _lines_fixture(
        _line("第一行", "一行目", "gentle", {"face": "smile"}),
        _line("第二行", "二行目", "happy", {"face": "smile"}),
        tts={"speed": 1.1, "temp": 0.9, "emotion": "happy"},
        tts_after=True,
    ),
    "escaped_quotes_and_backslashes": (
        '{"lines": [{"zh": "她说：\\"你好\\\\世界\\"！", "ja": "彼女は「こんにちは\\\\世界」と言った！", "emotion": "gentle", "act": {"face": "smile"}}]}'
    ),
    "unicode_and_surrogate_pairs": (
        '{"lines": [{"zh": "\\u4f60\\u597d \\uD83D\\uDE0A", "ja": "\\u3053\\u3093\\u306b\\u3061\\u306f \\uD83D\\uDE0A", "emotion": "happy", "act": {"face": "smile"}}]}'
    ),
    "raw_emoji": _lines_fixture(
        _line("指挥官，加油！🎉✨😊", "指揮官、頑張って！🎉✨😊", "happy", {"face": "wink", "fx": "sparkle"}),
        ensure_ascii=False,
    ),
    "braces_and_brackets_in_strings": _lines_fixture(
        _line("代码是 function() { return [1, 2]; } 哦", "コードは function() { return [1, 2]; } ですよ", "gentle", {"face": "smile"}),
    ),
    "nested_act": _lines_fixture(
        _line("嵌套动作测试", "ネストされたアクションのテスト", "shy", {"face": "blush", "pose": "pose_shy", "motion": "fidget", "blush": True, "fx": "heart"}),
    ),
    "invalid_act_values": _lines_fixture(
        _line("部分非法 act 字段", "一部不正な act フィールド", "gentle", {"face": "invalid/face/with/slashes", "pose": "valid_pose", "motion": "flying_high", "blush": "yes_very_blushing", "fx": 999}),
    ),
    "outfit_and_extra_act_keys": _lines_fixture(
        _line("非法 keys 测试", "不正なキーのテスト", "gentle", {"face": "smile", "outfit": "maid_uniform", "extra_param": 42}),
    ),
    "missing_or_invalid_emotion": _lines_fixture(
        _line("没有有效情绪", "有効な感情なし", "super_excited", {"face": "smile"}),
        _line("缺失情绪字段", "感情フィールドなし", act={"face": "smile"}),
    ),
    "empty_zh_and_ja": _lines_fixture(
        _line("   ", "", "gentle"),
        _line("有效行", "有効な行", "gentle"),
    ),
    "non_object_element": _lines_fixture(
        "invalid non-object element string",
        _line("第二行", "二行目", "gentle"),
    ),
    "truncated_inside_element": '{"lines": [{"zh": "行1", "ja": "行1", "emotion": "gentle"}, {"zh": "截断行", "ja": "中',
    "truncated_inside_string": '{"lines": [{"zh": "截断字符串',
    "truncated_between_elements": '{"lines": [{"zh": "行1", "ja": "行1", "emotion": "gentle"}, ',
    "legacy_format": json.dumps({
        "tts": {"speed": 1.0, "temp": 0.95, "emotion": "gentle"},
        "chinese": "旧格式中文内容",
        "japanese": "旧フォーマット日本語内容",
    }),
    "trailing_chatter": _lines_fixture(
        _line("回答结束", "回答終了", "gentle"),
        suffix="\n希望这个回答对您有帮助！如果有其他问题请随时问我。",
    ),
    "empty_lines_array": _lines_fixture(),
    "top_level_array": json.dumps(
        [
            _line("早上好。", "おはよう。", "happy", {"face": "smile"}),
            _line("今天天气真好。", "今日はいい天気だね。", "gentle", {"motion": "nod"}),
        ],
        ensure_ascii=False,
    ),
    "flat_object": json.dumps(
        _line("早上好。", "おはよう。", "happy", {"face": "smile"}),
        ensure_ascii=False,
    ),
    "unescaped_quotes": (
        '{"lines": [{"zh": "他说"早上好"就走了。", "ja": "「おはよう」と言って行った。", "emotion": "happy"}]}'
    ),
}


# =====================================================================
# Unit Tests for validate_line
# =====================================================================

def test_constants() -> None:
    assert "gentle" in EMOTIONS
    assert len(EMOTIONS) == 7
    assert "nod" in MOTIONS
    assert len(MOTIONS) == 8
    assert "sparkle" in FX
    assert len(FX) == 6


def test_validate_line_success() -> None:
    obj = {
        "zh": "  你好  ",
        "ja": " こんにちは ",
        "emotion": "gentle",
        "act": {
            "face": "smile",
            "pose": "pose_a",
            "motion": "nod",
            "blush": False,
            "fx": None,
        },
    }
    line, issues = validate_line(obj, ordinal=2)
    assert line is not None
    assert line.ordinal == 2
    assert line.zh == "你好"
    assert line.ja == "こんにちは"
    assert line.emotion == "gentle"
    assert line.act == {
        "face": "smile",
        "pose": "pose_a",
        "motion": "nod",
        "blush": False,
        "fx": None,
    }
    assert issues == []


@pytest.mark.parametrize(("raw", "expected_issue"), [
    pytest.param({"zh": "   ", "ja": ""}, "empty", id="empty_text"),
    pytest.param("not a dict", "non-object", id="non_object"),
])
def test_validate_line_dropped_inputs(raw: object, expected_issue: str) -> None:
    line, issues = validate_line(raw)
    assert line is None
    assert any(expected_issue in issue for issue in issues)


def test_validate_line_capping() -> None:
    long_zh = "中" * 2500
    line, issues = validate_line({"zh": long_zh, "ja": "テスト"})
    assert line is not None
    assert len(line.zh) == 2000
    assert any("exceeds 2000" in issue for issue in issues)


def test_validate_line_invalid_emotion() -> None:
    line, issues = validate_line({"zh": "测试", "emotion": "unknown_emo"})
    assert line is not None
    assert line.emotion is None
    assert any("invalid or missing emotion" in issue for issue in issues)


def test_validate_line_act_field_isolation() -> None:
    obj = {
        "zh": "测试",
        "emotion": "happy",
        "act": {
            "face": "invalid/face",
            "pose": "valid_pose",
            "motion": "dance",  # invalid
            "blush": "not_bool",  # invalid
            "fx": "laser",  # invalid
            "outfit": "swimsuit",  # rejected
            "custom": 123,  # rejected
        },
    }
    line, issues = validate_line(obj)
    assert line is not None
    # Only valid pose is kept
    assert line.act == {"pose": "valid_pose"}
    assert len(issues) == 6


# =====================================================================
# Fixture Behavior Tests
# =====================================================================

def test_fixture_normal() -> None:
    lines, result = _scan_fixture("normal")
    assert result.format == "lines"
    assert len(result.lines) == 2
    assert len(lines) == 2
    assert result.tts == {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}
    assert result.truncated is False
    assert result.trailing_text == ""


def test_fixture_preamble() -> None:
    _, result = _scan_fixture("preamble")
    assert result.format == "lines"
    assert len(result.lines) == 1
    assert result.truncated is False


def test_fixture_tts_after_lines() -> None:
    _, result = _scan_fixture("tts_after_lines")
    assert result.format == "lines"
    assert len(result.lines) == 2
    assert result.tts == {"speed": 1.1, "temp": 0.9, "emotion": "happy"}
    assert result.truncated is False


def test_fixture_braces_and_brackets_in_strings() -> None:
    _, result = _scan_fixture("braces_and_brackets_in_strings")
    assert len(result.lines) == 1
    assert "{ return [1, 2]; }" in result.lines[0].zh


def test_fixture_nested_act() -> None:
    _, result = _scan_fixture("nested_act")
    assert len(result.lines) == 1
    assert result.lines[0].act["face"] == "blush"
    assert result.lines[0].act["blush"] is True


def test_fixture_invalid_act_values() -> None:
    _, result = _scan_fixture("invalid_act_values")
    assert len(result.lines) == 1
    assert result.lines[0].act == {"pose": "valid_pose"}


def test_fixture_missing_or_invalid_emotion() -> None:
    _, result = _scan_fixture("missing_or_invalid_emotion")
    assert len(result.lines) == 2
    assert result.lines[0].emotion is None
    assert result.lines[1].emotion is None


@pytest.mark.parametrize(("fixture_name", "expected_zh"), [
    pytest.param("empty_zh_and_ja", "有效行", id="empty_zh_and_ja"),
    pytest.param("non_object_element", "第二行", id="non_object_element"),
])
def test_fixture_empty_or_non_object_element(fixture_name: str, expected_zh: str) -> None:
    _, result = _scan_fixture(fixture_name)
    assert len(result.lines) == 1
    assert result.lines[0].ordinal == 1
    assert result.lines[0].zh == expected_zh


def test_fixture_trailing_chatter() -> None:
    _, result = _scan_fixture("trailing_chatter")
    assert len(result.lines) == 1
    assert "希望这个回答对您有帮助" in result.trailing_text
    assert result.truncated is False


def test_fixture_empty_lines_array() -> None:
    _, result = _scan_fixture("empty_lines_array")
    assert result.format == "lines"
    assert result.lines == []
    assert result.truncated is False


# =====================================================================
# Property: Chunking Invariance
# =====================================================================

def test_chunking_invariance_all_fixtures() -> None:
    rng = random.Random(20261019)

    for name, text in FIXTURES.items():
        # 1. Whole feed (baseline)
        base_scanner = LineScanner()
        base_emitted = base_scanner.feed(text)
        base_res = base_scanner.finish()

        # 2. Char by char feed
        char_scanner = LineScanner()
        char_emitted: list[ScannedLine] = []
        for c in text:
            char_emitted.extend(char_scanner.feed(c))
        char_res = char_scanner.finish()

        assert char_res == base_res, f"Char-by-char mismatch in fixture '{name}'"
        assert char_emitted == base_emitted, f"Char-by-char emitted lines mismatch in fixture '{name}'"

        # 3. Every 2-way split
        for split_pos in range(len(text) + 1):
            s_scanner = LineScanner()
            s_emitted = s_scanner.feed(text[:split_pos])
            s_emitted.extend(s_scanner.feed(text[split_pos:]))
            s_res = s_scanner.finish()
            assert s_res == base_res, f"2-way split at {split_pos} failed in fixture '{name}'"
            assert s_emitted == base_emitted, f"2-way split emitted mismatch at {split_pos} in fixture '{name}'"

        # 4. 50 random partitions (seeded)
        for _ in range(50):
            n_cuts = rng.randint(1, min(10, max(1, len(text))))
            cut_points = sorted(rng.sample(range(len(text) + 1), min(n_cuts, len(text) + 1)))
            r_scanner = LineScanner()
            r_emitted: list[ScannedLine] = []
            prev = 0
            for pt in cut_points:
                r_emitted.extend(r_scanner.feed(text[prev:pt]))
                prev = pt
            r_emitted.extend(r_scanner.feed(text[prev:]))
            r_res = r_scanner.finish()
            assert r_res == base_res, f"Random partition failed in fixture '{name}'"
            assert r_emitted == base_emitted, f"Random partition emitted mismatch in fixture '{name}'"


# =====================================================================
# Property: Early Emission
# =====================================================================

def test_early_emission() -> None:
    text = FIXTURES["normal"]
    # Find the position right after the first line element's closing '}'
    first_zh_idx = text.find('"zh":')
    assert first_zh_idx > 0
    second_zh_idx = text.find('"zh":', first_zh_idx + 1)
    assert second_zh_idx > first_zh_idx
    line_close_idx = text.rfind("}", first_zh_idx, second_zh_idx) + 1
    assert line_close_idx > first_zh_idx

    scanner = LineScanner()
    # Feed chunk 1: from start up to and including the first line's closing '}'
    first_chunk = text[:line_close_idx]
    emitted = scanner.feed(first_chunk)

    # First line MUST be emitted now, BEFORE array closes or full reply exists
    assert len(emitted) == 1
    assert emitted[0].ordinal == 0
    assert emitted[0].zh == "你好呀，指挥官！"

    # Now feed the rest
    remainder = text[line_close_idx:]
    emitted_rest = scanner.feed(remainder)
    assert len(emitted_rest) == 1
    assert emitted_rest[0].ordinal == 1
    assert emitted_rest[0].zh == "今天天气真好呢。"

    result = scanner.finish()
    assert len(result.lines) == 2
    assert result.truncated is False


@pytest.mark.parametrize(("zh", "ja", "shown_zh", "shown_ja"), [
    ("*脸红*笨、笨蛋！", "*照れ*ば、ばか！", "（脸红）笨、笨蛋！", "（照れ）ば、ばか！"),
    ("*叹气* 真拿你没办法。", "*ため息* しょうがないなぁ。", "（叹气） 真拿你没办法。", "（ため息） しょうがないなぁ。"),
    ("我*真的*很开心！", "*本当*に嬉しい！", "我真的很开心！", "本当に嬉しい！"),
    ("2*3*4 等于 24。", "2*3*4は24だよ。", "2*3*4 等于 24。", "2*3*4は24だよ。"),
])
def test_validate_line_shows_an_action_in_asterisks_as_one_in_brackets(zh, ja, shown_zh, shown_ja) -> None:
    # The textbox showed the Markdown asterisks; an action reads as （脸红）, emphasis as its words.
    line, _ = validate_line({"zh": zh, "ja": ja, "emotion": "shy"})
    assert line is not None
    assert (line.zh, line.ja) == (shown_zh, shown_ja)


@pytest.mark.parametrize(("zh", "ja", "shown_zh", "shown_ja"), [
    ("今天*早上*8点，*一定*要来！", "今日は*午前*9時から、*本当*に楽しみ！", "今天早上8点，一定要来！", "今日は午前9時から、本当に楽しみ！"),
    ("我等了3*个小时*，*脸红*笨蛋！", "3*時間*待ったのに、*照れ*ばか！", "我等了3个小时，（脸红）笨蛋！", "3時間待ったのに、（照れ）ばか！"),
    ("跑了5*km*，*真的*好累！", "今日は3*D*映画で、*本当*に楽しみ！", "跑了5*km*，真的好累！", "今日は3*D*映画で、本当に楽しみ！"),
    ("用*Python*3，*脸红*笨蛋！", "2*3=6、*照れ*ばか！", "用*Python*3，（脸红）笨蛋！", "2*3=6、（照れ）ばか！"),
])
def test_validate_line_asterisk_spans_adjacent_to_digits_do_not_bridge(zh, ja, shown_zh, shown_ja) -> None:
    line, _ = validate_line({"zh": zh, "ja": ja, "emotion": "shy"})
    assert line is not None
    assert (line.zh, line.ja) == (shown_zh, shown_ja)


@pytest.mark.parametrize(("raw", "expected_zh", "expected_ja", "expected_voiced"), [
    (
        '{"tts": {"emotion": "shy"}, "chinese": "*脸红*笨、笨蛋！我*真的*很开心！", "japanese": "*照れ*ば、ばか！*本当*に嬉しい！"}',
        "（脸红）笨、笨蛋！我真的很开心！",
        "（照れ）ば、ばか！本当に嬉しい！",
        "*照れ*ば、ばか！*本当*に嬉しい！",
    ),
    (
        "中文：我*真的*很开心！\n日文：*照れ*ば、ばか！*本当*に嬉しい！",
        "我真的很开心！",
        "（照れ）ば、ばか！本当に嬉しい！",
        "*照れ*ば、ばか！*本当*に嬉しい！",
    ),
    (
        "我*真的*很开心！",
        "我真的很开心！",
        "我真的很开心！",
        "我*真的*很开心！",
    ),
])
def test_streaming_parser_legacy_and_plain_replies_show_asterisk_actions(
    raw, expected_zh, expected_ja, expected_voiced,
) -> None:
    from galgame2voice.services.streaming_parser import StreamingBilingualParser

    parser = StreamingBilingualParser()
    voiced: list[str] = []
    for idx in range(0, len(raw), 5):
        _, sentences = parser.feed_chunk(raw[idx : idx + 5])
        voiced.extend(sentences)
    zh, ja, remaining = parser.finalize()
    voiced.extend(remaining)
    assert parser.line_scanner.format == "unknown"
    assert (zh, ja) == (expected_zh, expected_ja)
    assert "".join(voiced) == expected_voiced


def test_validate_line_normalizes_emotion_case_and_spacing() -> None:
    line, issues = validate_line({"zh": "嗯。", "ja": "うん。", "emotion": " Happy "})
    assert line is not None
    assert line.emotion == "happy"
    assert not issues


@pytest.mark.parametrize(("act", "expected"), [
    ({"motion": "head_shake"}, {"motion": "head-shake"}),
    ({"motion": "Lean In"}, {"motion": "lean-in"}),
    ({"motion": " Nod "}, {"motion": "nod"}),
    ({"move": "Approach"}, {"move": "approach"}),
    ({"move": "close-up"}, {"move": "closeup"}),
    ({"move": "close_up"}, {"move": "closeup"}),
    ({"fx": "Heart"}, {"fx": "heart"}),
    ({"fx": ["heart"]}, {"fx": "heart"}),
    ({"fx": ["glow", "Sparkle"]}, {"fx": "sparkle"}),
    ({"motion": ["nod"]}, {"motion": "nod"}),
    ({"move": ["approach"]}, {"move": "approach"}),
    ({"fx": []}, {"fx": None}),
    ({"blush": "true"}, {"blush": True}),
    ({"blush": "False"}, {"blush": False}),
])
def test_validate_line_reads_act_words_in_other_spellings(act, expected) -> None:
    line, issues = validate_line({"zh": "嗯。", "ja": "うん。", "emotion": "happy", "act": act})
    assert line is not None
    assert line.act == expected
    assert not issues


def test_unescaped_quotes_in_zh_whole_and_chunked() -> None:
    text = FIXTURES["unescaped_quotes"]

    whole_scanner = LineScanner()
    whole_emitted = whole_scanner.feed(text)
    whole_result = whole_scanner.finish()

    assert len(whole_emitted) == 1
    assert len(whole_result.lines) == 1
    assert whole_result.lines[0].zh == '他说"早上好"就走了。'
    assert whole_result.lines[0].ja == "「おはよう」と言って行った。"
    assert whole_result.lines[0].emotion == "happy"
    assert whole_result.issues == []
    assert whole_result.truncated is False

    for step in (1, 7):
        chunk_scanner = LineScanner()
        chunk_emitted: list[ScannedLine] = []
        for idx in range(0, len(text), step):
            chunk_emitted.extend(chunk_scanner.feed(text[idx : idx + step]))
        chunk_result = chunk_scanner.finish()
        assert chunk_emitted == whole_emitted
        assert chunk_result == whole_result

    comma_scanner = LineScanner()
    comma_scanner.feed(
        '{"lines": [{"zh": "他说"早上好", 然后走了。", "ja": "「おはよう」と言って行った。", "emotion": "happy"}]}'
    )
    comma_result = comma_scanner.finish()
    assert len(comma_result.lines) == 1
    assert comma_result.lines[0].zh == '他说"早上好", 然后走了。'


def test_unescaped_quotes_in_ja_preserves_act() -> None:
    raw = (
        '{"lines": [{"zh": "他说早上好。", '
        '"ja": "彼は"おはよう"と言って行った。", '
        '"emotion": "gentle", "act": {"face": "smile"}}]}'
    )
    scanner = LineScanner()
    emitted = scanner.feed(raw)
    result = scanner.finish()

    assert len(emitted) == 1
    assert len(result.lines) == 1
    assert result.lines[0].zh == "他说早上好。"
    assert result.lines[0].ja == '彼は"おはよう"と言って行った。'
    assert result.lines[0].emotion == "gentle"
    assert result.lines[0].act == {"face": "smile"}
    assert result.issues == []


def test_escaped_quotes_and_broken_json_unchanged() -> None:
    emitted, escaped_res = _scan_fixture("escaped_quotes_and_backslashes")
    assert len(emitted) == 1
    assert len(escaped_res.lines) == 1
    assert escaped_res.lines[0].zh == '她说："你好\\世界"！'
    assert escaped_res.lines[0].act == {"face": "smile"}
    assert escaped_res.issues == []

    for broken in (
        '{"lines": [{"zh" "他说\\"早上好\\"就走了。", "ja": "「おはよう」", "emotion": "happy"}]}',
        '{"lines": [{"zh": "他说"早上好"就走了。", "ja" "「おはよう」", "emotion": "happy"}]}',
    ):
        scanner = LineScanner()
        assert scanner.feed(broken) == []
        res = scanner.finish()
        assert res.format == "lines"
        assert res.lines == []
        assert any("JSON decode error in line 0" in issue for issue in res.issues)


def test_repair_line_quotes_helper() -> None:
    raw_zh = '{"zh": "他说"早上好"就走了。", "ja": "「おはよう」と言って行った。", "emotion": "happy"}'
    repaired_zh = repair_line_quotes(raw_zh)
    assert json.loads(repaired_zh) == {
        "zh": '他说"早上好"就走了。',
        "ja": "「おはよう」と言って行った。",
        "emotion": "happy",
    }

    raw_ja_act = '{"zh": "早安。", "ja": "彼は"おはよう"と言った。", "act": {"face": "smile"}}'
    repaired_ja_act = repair_line_quotes(raw_ja_act)
    assert '"act": {"face": "smile"}' in repaired_ja_act
    assert json.loads(repaired_ja_act) == {
        "zh": "早安。",
        "ja": '彼は"おはよう"と言った。',
        "act": {"face": "smile"},
    }

    raw_emo = '{"zh": "早安。", "ja": "おはよう。", "emotion": ""happy""}'
    assert json.loads(repair_line_quotes(raw_emo))["emotion"] == '"happy"'

    valid = '{"zh": "她说：\\"你好\\"！", "ja": "こんにちは！", "emotion": "gentle"}'
    assert repair_line_quotes(valid) == valid

    broken = '{"zh": "他说"早上好"就走了。", "ja" "「おはよう」"}'
    assert repair_line_quotes(broken) == broken



def _feed_by_step(text: str, step: int | None):
    scanner = LineScanner()
    if step is None:
        emitted = scanner.feed(text)
    else:
        emitted = []
        for idx in range(0, len(text), step):
            emitted.extend(scanner.feed(text[idx : idx + step]))
    return emitted, scanner.finish()


def test_top_level_array_whole_and_chunked_1_and_7() -> None:
    payload = [
        {"zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {"face": "smile"}},
        {"zh": "今天天气真好。", "ja": "今日はいい天気だね。", "emotion": "gentle", "act": {"motion": "nod"}},
    ]
    variants = (
        json.dumps(payload, ensure_ascii=False),
        "[\n  " + ",\n  ".join(json.dumps(item, ensure_ascii=False) for item in payload) + "\n]",
    )
    for raw in variants:
        for step in (None, 1, 7):
            emitted, result = _feed_by_step(raw, step)
            assert result.format == "lines"
            assert result.truncated is False
            assert emitted == result.lines
            assert [(line.ordinal, line.zh, line.ja, line.emotion, line.act) for line in result.lines] == [
                (0, "早上好。", "おはよう。", "happy", {"face": "smile"}),
                (1, "今天天气真好。", "今日はいい天気だね。", "gentle", {"motion": "nod"}),
            ]

    # First element emits immediately before the second element or closing ']' arrives
    compact = variants[0]
    first_close = compact.index("}}", compact.index('"face"')) + 2
    early_scanner = LineScanner()
    first_batch = early_scanner.feed(compact[:first_close])
    assert len(first_batch) == 1 and first_batch[0].zh == "早上好。"
    second_batch = early_scanner.feed(compact[first_close:])
    assert len(second_batch) == 1 and second_batch[0].zh == "今天天气真好。"
    assert early_scanner.finish().truncated is False


def test_flat_root_object_emits_single_line() -> None:
    raw = json.dumps(
        {"zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {"face": "smile"}},
        ensure_ascii=False,
    )
    for step in (None, 1, 7):
        emitted, result = _feed_by_step(raw, step)
        assert result.format == "lines"
        assert result.truncated is False
        assert emitted == result.lines
        assert len(result.lines) == 1
        assert (
            result.lines[0].ordinal,
            result.lines[0].zh,
            result.lines[0].ja,
            result.lines[0].emotion,
            result.lines[0].act,
        ) == (0, "早上好。", "おはよう。", "happy", {"face": "smile"})

    _, ja_only = _feed_by_step('{"ja": "おはよう。", "emotion": "gentle"}', 7)
    assert ja_only.format == "lines"
    assert len(ja_only.lines) == 1 and ja_only.lines[0].ja == "おはよう。" and ja_only.lines[0].zh == ""

    _, non_str = _feed_by_step('{"zh": 123}', 1)
    assert non_str.format == "unknown"
    assert non_str.lines == []


def test_one_flat_object_per_line_keeps_every_line() -> None:
    # A model that drops the lines wrapper and writes one object per line (JSONL) used to keep
    # only the first line; the rest went to trailing_text, which nothing reads.
    first = json.dumps({"zh": "你好。", "ja": "こんにちは。", "emotion": "gentle"}, ensure_ascii=False)
    second = json.dumps({"zh": "再见。", "ja": "またね。", "emotion": "happy"}, ensure_ascii=False)
    for sep in ("\n", "\r\n", ",\n", ""):
        raw = first + sep + second
        for step in (None, 1, 7):
            emitted, result = _feed_by_step(raw, step)
            assert result.format == "lines"
            assert result.truncated is False
            assert emitted == result.lines
            assert [(line.ordinal, line.zh) for line in result.lines] == [(0, "你好。"), (1, "再见。")]
            assert result.trailing_text == ""

    # Prose after a flat line is still trailing text, and a lines-wrapped root still ends the reply.
    _, prose = _feed_by_step(first + "\n希望你喜欢 {笑}", 1)
    assert [line.zh for line in prose.lines] == ["你好。"]
    assert prose.trailing_text == "\n希望你喜欢 {笑}"
    wrapped = json.dumps({"lines": [json.loads(first)]}, ensure_ascii=False)
    _, after_wrapped = _feed_by_step(wrapped + "\n" + second, 1)
    assert [line.zh for line in after_wrapped.lines] == ["你好。"]
    assert after_wrapped.trailing_text == "\n" + second


def test_a_tts_object_on_its_own_line_keeps_the_lines_after_it() -> None:
    # Some models write the tts settings as their own object before the lines; the lines after it
    # were shown, voiced and saved as raw JSON.
    tts = json.dumps({"tts": {"speed": 1.0, "emotion": "happy"}}, ensure_ascii=False)
    first = json.dumps({"zh": "你好。", "ja": "こんにちは。", "emotion": "happy"}, ensure_ascii=False)
    second = json.dumps({"zh": "再见。", "ja": "またね。", "emotion": "sad"}, ensure_ascii=False)
    wrapped = json.dumps({"lines": [json.loads(first), json.loads(second)]}, ensure_ascii=False)
    array = json.dumps([json.loads(first), json.loads(second)], ensure_ascii=False)
    for raw in (
        tts + "\n" + first + "\n" + second,
        tts + "\n" + wrapped,
        tts + ",\n" + first + ",\n" + second,
        tts + "\n" + array,
        tts + ",\n" + array,
    ):
        for step in (None, 1, 7):
            emitted, result = _feed_by_step(raw, step)
            assert result.format == "lines"
            assert result.truncated is False
            assert emitted == result.lines
            assert [line.zh for line in result.lines] == ["你好。", "再见。"]
            assert result.tts == {"speed": 1.0, "emotion": "happy"}
            assert result.trailing_text == ""


def test_only_a_lone_tts_root_reopens_the_next_object() -> None:
    # A legacy reply carries tts alongside chinese/japanese and must still close the root cleanly.
    legacy = FIXTURES["legacy_format"]
    _, legacy_broken = _feed_by_step(legacy + '\n{"note": "cut', 1)
    assert legacy_broken.format == "unknown"
    assert legacy_broken.truncated is False
    assert legacy_broken.trailing_text == '\n{"note": "cut'

    _, legacy_brace = _feed_by_step(legacy + "\n{笑}", 1)
    assert legacy_brace.format == "unknown"
    assert legacy_brace.truncated is False
    assert legacy_brace.trailing_text == "\n{笑}"

    # An earlier tts root must not keep a later non-line object reopening the stream.
    tts = json.dumps({"tts": {"speed": 1.0}}, ensure_ascii=False)
    first = json.dumps({"zh": "你好。", "ja": "こんにちは。"}, ensure_ascii=False)
    second = json.dumps({"zh": "再见。", "ja": "またね。"}, ensure_ascii=False)
    _, after_note = _feed_by_step(tts + "\n" + first + '\n{"note": "done"}\n' + second, 1)
    assert [line.zh for line in after_note.lines] == ["你好。"]
    assert after_note.trailing_text == "\n" + second


def test_a_flat_line_that_does_not_parse_keeps_it_or_the_lines_after() -> None:
    # 他说"早上好"就走了。 gets the quote repair a lines element gets; a line that still does not
    # parse no longer swallows the lines after it.
    first = json.dumps({"zh": "你好。", "ja": "こんにちは。"}, ensure_ascii=False)
    quoted = '{"zh": "他说"早上好"就走了。", "ja": "彼は「おはよう」と言って行った。"}'
    last = json.dumps({"zh": "再见。", "ja": "またね。"}, ensure_ascii=False)
    for step in (None, 1, 7):
        _, result = _feed_by_step(first + "\n" + quoted + "\n" + last, step)
        assert [line.zh for line in result.lines] == ["你好。", '他说"早上好"就走了。', "再见。"]
        assert result.trailing_text == ""
    _, alone = _feed_by_step(quoted, 1)
    assert [line.zh for line in alone.lines] == ['他说"早上好"就走了。']
    _, after_broken = _feed_by_step('{"zh": "嗯。", "ja": "うん。", oops}\n' + last, 1)
    assert [line.zh for line in after_broken.lines] == ["再见。"]
    # A trailing comma is forgiven, so that line is kept too.
    _, trailing_comma = _feed_by_step('{"zh": "嗯。", "ja": "うん。",}\n' + last, 1)
    assert [line.zh for line in trailing_comma.lines] == ["嗯。", "再见。"]


def test_one_line_with_an_unpaired_quote_or_brace_keeps_the_lines_after_it() -> None:
    # 他说“明天见"就走了。 mixes a full-width and an ASCII quote, so the quotes never pair up
    # again; a missing } after act leaves the element open. Neither should drop the rest.
    first = '{"zh": "早上好。", "ja": "おはよう。", "emotion": "happy"}'
    odd_quote = '{"zh": "他说“明天见"就走了。", "ja": "彼は帰った。", "emotion": "gentle"}'
    open_act = '{"zh": "嗯。", "ja": "うん。", "emotion": "shy", "act": {"face": "smile"}'
    last = '{"zh": "我们也走吧。", "ja": "私たちも行こう。", "emotion": "gentle"}'
    for middle, zh in ((odd_quote, "他说“明天见\"就走了。"), (open_act, "嗯。")):
        raw = '{"tts": {"emotion": "happy"}, "lines": [' + ", ".join((first, middle, last)) + "]}"
        for step in (None, 1, 7):
            _, result = _feed_by_step(raw, step)
            assert [line.zh for line in result.lines] == ["早上好。", zh, "我们也走吧。"]
            assert result.lines[2].ja == "私たちも行こう。"
            assert result.truncated is False
    # A reply that was cut off still reads as truncated and keeps only the lines that closed.
    cut = '{"lines": [' + first + ", " + odd_quote + ', {"zh": "我们也走吧。", "ja": "私たちも行こう。"}'
    _, result = _feed_by_step(cut, 1)
    assert result.truncated is True
    assert [line.zh for line in result.lines] == ["早上好。"]


def test_open_line_recovery_handles_pretty_json_trailing_tts_chatter_and_key_order() -> None:
    first = '{"zh": "早上好。", "ja": "おはよう。", "emotion": "happy"}'
    odd_quote = '{"zh": "他说“明天见"就走了。", "ja": "彼は帰った。", "emotion": "gentle"}'
    open_act = '{"zh": "嗯。", "ja": "うん。", "emotion": "shy", "act": {"face": "smile"}'
    last = '{"zh": "我们也走吧。", "ja": "私たちも行こう。", "emotion": "gentle"}'

    # Pretty-printed JSON (newlines/spaces between }, ], }), trailing comma, and top-level array
    for raw, expected_zh in (
        (
            '{\n  "tts": {"emotion": "happy"},\n  "lines": [\n'
            f"    {first},\n    {odd_quote},\n    {last}\n  ]\n}}",
            ["早上好。", '他说“明天见"就走了。', "我们也走吧。"],
        ),
        (
            '{\n  "lines": [\n'
            f"    {first},\n    {open_act},\n    {last},\n  ]\n}}",
            ["早上好。", "嗯。", "我们也走吧。"],
        ),
        (
            f"[\n  {odd_quote},\n  {last}\n]",
            ['他说“明天见"就走了。', "我们也走吧。"],
        ),
        # Missing } on the last line itself
        (
            '{"lines": [' + ", ".join((first, open_act)) + "]}",
            ["早上好。", "嗯。"],
        ),
        # Next line starts with "emotion" instead of "zh"/"ja"
        (
            '{"lines": ['
            + odd_quote
            + ', {"emotion": "happy", "zh": "我们也走吧。", "ja": "私たちも行こう。"}]}',
            ['他说“明天见"就走了。', "我们也走吧。"],
        ),
        # Trailing chatter after ]}
        (
            '{"lines": [' + ", ".join((odd_quote, last)) + "]}\n希望这个回答对您有帮助！",
            ['他说“明天见"就走了。', "我们也走吧。"],
        ),
        # Two lines with unpaired quotes must not be merged into one hybrid line
        (
            '{"lines": ['
            + ", ".join(
                (
                    odd_quote,
                    '{"zh": "她说“再见"就哭了。", "ja": "彼女は泣いた。", "emotion": "sad"}',
                    last,
                )
            )
            + "]}",
            ['他说“明天见"就走了。', '她说“再见"就哭了。', "我们也走吧。"],
        ),
    ):
        for step in (None, 1, 7):
            _, result = _feed_by_step(raw, step)
            assert [line.zh for line in result.lines] == expected_zh
            assert result.truncated is False

    # tts block after lines is preserved alongside recovered lines
    tts_after = (
        '{"lines": ['
        + ", ".join((odd_quote, last))
        + '], "tts": {"speed": 1.1, "emotion": "happy"}}'
    )
    for step in (None, 1, 7):
        _, result = _feed_by_step(tts_after, step)
        assert [line.zh for line in result.lines] == ['他说“明天见"就走了。', "我们也走吧。"]
        assert result.tts == {"speed": 1.1, "emotion": "happy"}
        assert result.truncated is False


def test_open_line_recovery_does_not_clear_truncation_on_bracket_inside_cut_string() -> None:
    # A normal stream cut off right after ']' or ']}' inside a string must stay truncated.
    for cut in (
        '{"lines": [{"zh": "早上好。", "ja": "おはよう。"}, {"zh": "[happy]',
        '{"lines": [{"zh": "早上好。", "ja": "おはよう。"}, {"zh": "dict = {k: [1]}',
        '[{"zh": "早上好。", "ja": "おはよう。"}, {"zh": "[happy]',
    ):
        for step in (None, 1, 7):
            _, result = _feed_by_step(cut, step)
            assert result.truncated is True
            assert [line.zh for line in result.lines] == ["早上好。"]

def test_quotes_in_the_last_japanese_field_keep_that_line_and_the_next() -> None:
    first = '{"zh": "你好。", "ja": "こんにちは。"}'
    quoted = '{"zh": "早上好。", "ja": "彼は"おはよう"と言った。"}'
    last = '{"zh": "再见。", "ja": "またね。"}'
    for step in (None, 1, 7):
        _, result = _feed_by_step(first + "\n" + quoted + "\n" + last, step)
        assert [line.zh for line in result.lines] == ["你好。", "早上好。", "再见。"]
        assert result.lines[1].ja == '彼は"おはよう"と言った。' and result.truncated is False
    _, alone = _feed_by_step(quoted, 1)
    assert [line.ja for line in alone.lines] == ['彼は"おはよう"と言った。'] and alone.truncated is False


def test_bracketed_emotion_plain_text_and_legacy_format_unchanged() -> None:
    from galgame2voice.services.streaming_parser import StreamingBilingualParser

    plain = "[happy] 今天真开心！"
    for step in (None, 1, 7):
        emitted, result = _feed_by_step(plain, step)
        assert emitted == []
        assert result.format == "unknown"
        assert result.lines == []
        assert result.truncated is False

    parser = StreamingBilingualParser()
    for idx in range(0, len(plain), 7):
        parser.feed_chunk(plain[idx : idx + 7])
    zh, ja, _ = parser.finalize()
    assert parser.line_scanner.format == "unknown"
    assert zh == "今天真开心！"
    assert "今天真开心！" in ja
    assert parser.get_emotion() == "happy"

    for step in (None, 1, 7):
        legacy_emitted, legacy_res = _feed_by_step(FIXTURES["legacy_format"], step)
        assert legacy_emitted == []
        assert legacy_res.format == "unknown"
        assert legacy_res.lines == []
        assert legacy_res.tts == {"speed": 1.0, "temp": 0.95, "emotion": "gentle"}
        assert legacy_res.truncated is False



def test_markdown_bold_is_not_shown_in_a_line():
    line, _ = validate_line({"zh": "这是**重点**，**真的**！", "ja": "**本当**に大事なの！", "emotion": "happy"})
    assert line.zh == "这是重点，真的！"
    assert line.ja == "本当に大事なの！"
    # Not Markdown: 2**3 stays as written.
    line, _ = validate_line({"zh": "2**3**4 等于多少？", "ja": "x", "emotion": "happy"})
    assert line.zh == "2**3**4 等于多少？"


def test_markdown_bold_adjacent_to_digits_and_multiple_spans():
    line, _ = validate_line({"zh": "今天**早上**8点见！", "ja": "今日は**午前**9時にね！", "emotion": "happy"})
    assert line.zh == "今天早上8点见！"
    assert line.ja == "今日は午前9時にね！"

    line, _ = validate_line(
        {"zh": "今天**早上**8点，**一定**要来！", "ja": "今日は**午前**9時から、**本当**に楽しみ！", "emotion": "happy"}
    )
    assert line.zh == "今天早上8点，一定要来！"
    assert line.ja == "今日は午前9時から、本当に楽しみ！"

    line, _ = validate_line({"zh": "我等了3**个小时**，**真的**好累！", "ja": "x", "emotion": "sad"})
    assert line.zh == "我等了3个小时，真的好累！"

    # Ambiguous ASCII**digit skips only that span instead of bridging across to the next bold span.
    line, _ = validate_line({"zh": "用**Python**3，还有**重点**！", "ja": "x", "emotion": "happy"})
    assert line.zh == "用**Python**3，还有重点！"

    # Same when the ambiguous alnum**alnum boundary is on the opening side of the first span.
    line, _ = validate_line(
        {
            "zh": "跑了5**km**，**真的**好累！",
            "ja": "今日は3**D**映画で、**本当**に楽しみ！",
            "emotion": "happy",
        }
    )
    assert line.zh == "跑了5**km**，真的好累！"
    assert line.ja == "今日は3**D**映画で、本当に楽しみ！"

    line, _ = validate_line({"zh": "PS**5**，**好想玩**，**真的**！", "ja": "2**3是**8**！", "emotion": "happy"})
    assert line.zh == "PS**5**，好想玩，真的！"
    assert line.ja == "2**3是8！"


@pytest.mark.parametrize(
    "raw",
    [
        '{"lines":[{"zh":"嗯，好。","ja":"うん、いいよ。","emotion":"happy",}]}',
        '{"tts":{"speed":1.0,},"lines":[{"zh":"嗯，好。","ja":"うん、いいよ。","emotion":"happy","act":{"face":"smile",},}]}',
        '{"lines":[{"zh":"嗯，\n好。","ja":"うん、\nいいよ。","emotion":"happy"}]}',
    ],
)
def test_lines_with_a_trailing_comma_or_raw_newline_are_kept(raw):
    # Models often leave a trailing comma, or a real line break inside a string.
    scanner = LineScanner()
    scanner.feed(raw)
    result = scanner.finish()
    assert [line.emotion for line in result.lines] == ["happy"]
    assert result.lines[0].zh.replace("\n", "") == "嗯，好。"
    assert result.lines[0].ja.replace("\n", "") == "うん、いいよ。"


def test_a_note_after_a_line_does_not_swallow_the_next_line() -> None:
    text = (
        '{"lines":[\n'
        '  {"zh": "你好", "ja": "こんにちは", "emotion": "happy"}, // 打招呼\n'
        '  {"zh": "嗯", "ja": "うん"} // 点头\n'
        ']}'
    )
    scanner = LineScanner()
    for i in range(0, len(text), 3):
        scanner.feed(text[i:i + 3])
    result = scanner.finish()

    assert [(line.zh, line.ja) for line in result.lines] == [("你好", "こんにちは"), ("嗯", "うん")]


def test_a_line_with_the_long_field_names_is_kept() -> None:
    text = '{"lines":[{"chinese":"你好呀","japanese":"こんにちは","emotion":"happy"},{"zh":"嗯","ja":"うん"}]}'
    scanner = LineScanner()
    for i in range(0, len(text), 3):
        scanner.feed(text[i:i + 3])
    result = scanner.finish()

    assert [(line.zh, line.ja, line.emotion) for line in result.lines] == [
        ("你好呀", "こんにちは", "happy"),
        ("嗯", "うん", None),
    ]


def test_unescaped_quotes_in_long_field_names_are_repaired() -> None:
    wrapped = (
        '{"lines":[{"chinese":"他说"早上好"就走了。",'
        '"japanese":"彼は「おはよう」と言って行った。","emotion":"happy"}]}'
    )
    _, res_cn = _feed_by_step(wrapped, 3)
    assert [(line.zh, line.ja, line.emotion) for line in res_cn.lines] == [
        ('他说"早上好"就走了。', "彼は「おはよう」と言って行った。", "happy")
    ]

    top_array = '[{"chinese":"他说早上好。","japanese":"彼は"おはよう"と言って行った。","act":{"face":"smile"}}]'
    _, res_ja = _feed_by_step(top_array, 3)
    assert [(line.zh, line.ja, line.act) for line in res_ja.lines] == [
        ("他说早上好。", '彼は"おはよう"と言って行った。', {"face": "smile"})
    ]

    _, broken = _feed_by_step('{"lines":[{"chinese":"他说"早上好"就走了。","japanese" "「おはよう」"}]}', None)
    assert broken.lines == []
    assert any("JSON decode error in line 0" in issue for issue in broken.issues)


@pytest.mark.parametrize(("zh", "ja", "expected"), [
    ("芳乃：早上好", "芳乃：おはよう", ("早上好", "おはよう")),
    ("芳乃: 早", "よしの: おは", ("早", "おは")),
    ("[芳乃] 早", "[芳乃] おは", ("早", "おは")),
    ("【芳乃】：早上好", "【よしの】：おはよう", ("早上好", "おはよう")),
    ("[芳乃]: 早", "[よしの]: おは", ("早", "おは")),
    ("【芳乃】：", "【よしの】：", ("【芳乃】：", "【よしの】：")),
    ("早上好", "芳乃：おはよう", ("早上好", "おはよう")),
    ("将臣：你好", "将臣：こんにちは", ("将臣：你好", "将臣：こんにちは")),
    ("注意：别动", "注意：動かないで", ("注意：别动", "注意：動かないで")),
    ("芳乃：十点半见", "10:30に会おう", ("十点半见", "10:30に会おう")),
    ("芳乃：看这个", "https://example.comを見て", ("看这个", "https://example.comを見て")),
    ("芳乃：注意：别动", "注意：動かないで", ("注意：别动", "注意：動かないで")),
    ("芳乃：", "芳乃：", ("芳乃：", "芳乃：")),
])
def test_strip_speaker_label_drops_only_the_characters_own_name(zh, ja, expected):
    from galgame2voice.services.chat_pipelines.line_scanner import strip_speaker_label
    assert strip_speaker_label(zh, ja, "芳乃") == expected


def test_strip_speaker_label_handles_spaced_and_parenthesized_character_names():
    from galgame2voice.services.chat_pipelines.line_scanner import strip_speaker_label
    assert strip_speaker_label("朝武 芳乃：早上好", "よしの：おはよう", "朝武 芳乃") == ("早上好", "おはよう")
    assert strip_speaker_label("安娜 (V2)：你好", "アンナ：こんにちは", "安娜 (V2)") == ("你好", "こんにちは")


@pytest.mark.parametrize("tag", ["恥ずかしい", "悲しい", "寂しい", "楽しい", "ツンデレ", "嬉しい", "喜び", "優しく"])
def test_a_leading_emotion_tag_is_not_shown_or_voiced(tag) -> None:
    from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts

    line, _ = validate_line({"zh": "【害羞】那、那个……", "ja": f"【{tag}】あ、あの……", "emotion": "shy"})
    assert (line.zh, line.ja, line.emotion) == ("那、那个……", "あ、あの……", "shy")
    assert tag not in normalize_japanese_for_tts(line.ja)

    # Whole and chunked, as the reply streams in.
    raw = '{"lines": [{"zh": "[shy] 那、那个……", "ja": "【%s】あ、あの……", "emotion": "shy"}]}' % tag
    for step in (None, 1, 7):
        _, result = _feed_by_step(raw, step)
        assert [(item.zh, item.ja) for item in result.lines] == [("那、那个……", "あ、あの……")]


def test_a_leading_emotion_tag_fills_a_missing_emotion() -> None:
    line, _ = validate_line({"zh": "【伤心】别走……", "ja": "【悲しい】行かないで……"})
    assert (line.zh, line.ja, line.emotion) == ("别走……", "行かないで……", "sad")
    # The line's own emotion wins over the tag.
    line, _ = validate_line({"zh": "【开心】好耶！", "ja": "やった！", "emotion": "tsundere"})
    assert (line.zh, line.emotion) == ("好耶！", "tsundere")


@pytest.mark.parametrize(
    ("zh", "ja"),
    [
        # An inner thought in （） is said, not a tag.
        ("（好寂寞……）好想见你。", "（寂しい…）会いたいな。"),
        # A name or a sound in 【】 is not a feeling.
        ("【芳乃】早上好。", "【芳乃】おはよう。"),
        ("【叮咚】有人来了。", "【ピンポーン】誰か来た。"),
        # An inner-voice monologue or title whose text happens to include an emotion word is not a tag.
        ("【心声：其实我很开心】哼，我就陪你一下吧。", "【心の声：本当はすごく嬉しい】ふん、付き合ってあげるわ。"),
        ("【愤怒的小鸟】真好玩。", "【おこさまランチ】おいしいよ！"),
        # Nested or mismatched brackets must not strip up to an inner ） and leave a stray 】.
        ("【芳乃（微笑）】早上好。", "【芳乃（微笑）】おはよう。"),
        ("【害羞）那、那个……", "[shy）あ、あの……"),
    ],
)
def test_brackets_that_are_not_an_emotion_tag_are_kept(zh, ja) -> None:
    line, _ = validate_line({"zh": zh, "ja": ja, "emotion": "gentle"})
    assert (line.zh, line.ja) == (zh, ja)


@pytest.mark.parametrize(
    "bad",
    [
        '{"zh": "今天也加油吧！"，"ja": "今日も頑張ろう！", "emotion": "gentle"}',
        '{"zh": "今天也加油吧！", "ja": "今日も頑張ろう！"，"emotion": "gentle"}',
        '{"zh": "今天也加油吧！" ， "ja": "今日も頑張ろう！"， "emotion": "gentle"}',
    ],
)
def test_a_full_width_comma_between_fields_keeps_them_apart(bad) -> None:
    first = '{"zh": "早上好。", "ja": "おはよう。", "emotion": "happy"}'
    for raw in ('{"tts": {"speed": 1.0}, "lines": [' + first + ", " + bad + "]}", first + "\n" + bad):
        for step in (None, 1, 7):
            _, result = _feed_by_step(raw, step)
            assert [(line.zh, line.ja, line.emotion) for line in result.lines] == [
                ("早上好。", "おはよう。", "happy"),
                ("今天也加油吧！", "今日も頑張ろう！", "gentle"),
            ]


def test_a_full_width_comma_inside_a_line_is_kept() -> None:
    # ，at the end of a value, or before quoted words that look like a field name, stays in the line.
    raw = '{"zh": "你好，", "ja": "こんにちは，", "emotion": "gentle"}\n{"zh": "他说"好的，"ja"是日语"。", "ja": "うん。"}'
    for step in (None, 1, 7):
        _, result = _feed_by_step(raw, step)
        assert [(line.zh, line.ja) for line in result.lines] == [
            ("你好，", "こんにちは，"),
            ('他说"好的，"ja"是日语"。', "うん。"),
        ]
