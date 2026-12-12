"""
Edge-case tests for LineScanner, line validation, JSON repair, and streaming recovery.
"""

from __future__ import annotations

import pytest

from galgame2voice.services.chat_pipelines import line_scanner, line_validation
from galgame2voice.services.chat_pipelines.line_scanner import (
    LineScanner,
    _has_unmatched_array_close,
    _is_think_prefix,
    _parses_as_line,
    aggregate,
    loads_line_json,
    strip_speaker_label,
    validate_line,
)


def _scan_steps(raw: str, steps: tuple[int | None, ...] = (None, 1, 5)):
    """Feeds raw text under multiple chunking granularities and asserts chunking invariance."""
    results = []
    for step in steps:
        scanner = LineScanner()
        emitted = []
        if step is None:
            emitted.extend(scanner.feed(raw))
        else:
            for i in range(0, len(raw), step):
                emitted.extend(scanner.feed(raw[i : i + step]))
        res = scanner.finish()
        results.append((emitted, res))
    base_emitted, base_res = results[0]
    for emitted, res in results[1:]:
        assert emitted == base_emitted
        assert res == base_res
    return base_emitted, base_res


# =====================================================================
# line_validation edge cases
# =====================================================================


def test_validate_line_non_string_zh_ja_and_ja_capping() -> None:
    line, issues = validate_line({"zh": 123, "ja": "こんにちは", "emotion": "happy"})
    assert line is not None
    assert (line.zh, line.ja) == ("", "こんにちは")
    assert any("zh must be a string, got int" in i for i in issues)

    line_ja_bad, issues_ja = validate_line({"zh": "你好", "ja": ["not", "str"], "emotion": "happy"})
    assert line_ja_bad is not None
    assert (line_ja_bad.zh, line_ja_bad.ja) == ("你好", "")
    assert any("ja must be a string, got list" in i for i in issues_ja)

    line_capped, issues_cap = validate_line({"zh": "你好", "ja": "あ" * 2200, "emotion": "gentle"})
    assert line_capped is not None
    assert len(line_capped.ja) == 2000
    assert any("ja exceeds 2000" in i for i in issues_cap)


def test_validate_line_non_dict_act_and_invalid_pose_and_move() -> None:
    line, issues = validate_line({"zh": "你好", "ja": "こんにちは", "emotion": "happy", "act": "smile"})
    assert line is not None
    assert line.act == {}
    assert any("act must be a dict, got str" in i for i in issues)

    line2, issues2 = validate_line(
        {
            "zh": "你好",
            "ja": "こんにちは",
            "emotion": "happy",
            "act": {
                "pose": "bad\\pose",
                "move": None,
                "motion": ["unknown_only"],
                "fx": [123, "unknown"],
            },
        }
    )
    assert line2 is not None
    assert line2.act == {}
    assert any("invalid act pose" in i for i in issues2)
    assert any("invalid act move" in i for i in issues2)
    assert any("invalid act motion" in i for i in issues2)
    assert any("invalid act fx" in i for i in issues2)


def test_strip_speaker_label_empty_name_and_empty_ja_rest() -> None:
    assert strip_speaker_label("芳乃：早", "よしの：おは", None) == ("芳乃：早", "よしの：おは")
    assert strip_speaker_label("芳乃：早", "よしの：おは", "   ") == ("芳乃：早", "よしの：おは")
    # Japanese label with only whitespace after it must not be stripped into an empty string.
    assert strip_speaker_label("芳乃：早", "よしの：   ", "芳乃") == ("早", "よしの：   ")


def test_aggregate_joins_lines() -> None:
    l1, _ = validate_line({"zh": "你好，", "ja": "こんにちは、", "emotion": "happy"}, ordinal=0)
    l2, _ = validate_line({"zh": "世界！", "ja": "世界！", "emotion": "gentle"}, ordinal=1)
    assert l1 is not None and l2 is not None
    assert aggregate([l1, l2]) == ("你好，世界！", "こんにちは、世界！")


def test_reexports_from_line_scanner_match_line_validation() -> None:
    for sym in (
        "EMOTIONS",
        "MOTIONS",
        "MOVES",
        "FX",
        "ScannedLine",
        "ScanResult",
        "validate_line",
        "aggregate",
        "strip_speaker_label",
        "show_asterisk_actions",
        "_strip_markdown_bold",
        "_act_word",
        "_match_named_label",
        "_leading_name_label",
    ):
        assert getattr(line_scanner, sym) is getattr(line_validation, sym)


# =====================================================================
# JSON helper & single-pass parsing edges
# =====================================================================


def test_loads_line_json_falls_back_through_comma_and_quote_repair() -> None:
    raw = '{"zh": "他说"你好""，"ja": "うん",}'
    parsed = loads_line_json(raw)
    assert parsed == {"zh": '他说"你好"', "ja": "うん"}

    assert _parses_as_line('{"zh": "ok", "ja": "はい",}') is True
    assert _parses_as_line('{"zh": "broken') is False


def test_has_unmatched_array_close_tracks_nested_arrays() -> None:
    assert _has_unmatched_array_close('{"a": [1, [2, 3]]}') is False
    assert _has_unmatched_array_close('{"a": [1, [2, 3]]]}') is True
    assert _has_unmatched_array_close('{"a": "literal ] inside string"}') is False


def test_merged_looking_valid_line_is_parsed_only_once(monkeypatch) -> None:
    # A valid line containing `, {"zh": ` (e.g. inside an extra nested list) triggers
    # the looks_merged check; it must reuse the already-parsed dict instead of parsing twice.
    calls = 0
    real_loads = line_scanner.loads_line_json

    def counting_loads(raw_json: str):
        nonlocal calls
        calls += 1
        return real_loads(raw_json)

    monkeypatch.setattr(line_scanner, "loads_line_json", counting_loads)
    raw = '{"lines": [{"zh": "示例", "ja": "テスト", "emotion": "happy", "extra": [1, {"zh": "nested"}]}]}'
    scanner = LineScanner()
    emitted = scanner.feed(raw)
    res = scanner.finish()

    assert len(emitted) == 1
    assert res.truncated is False
    assert emitted[0].zh == "示例"
    assert calls == 0


# =====================================================================
# Think tags, fences, and root-opening edge cases
# =====================================================================


def test_think_prefix_and_truncated_partial_think_open() -> None:
    assert _is_think_prefix("plain text") is False

    scanner = LineScanner()
    assert scanner.feed("") == []
    assert scanner.feed("<thi") == []
    res = scanner.finish()
    assert res.truncated is True
    assert "stream truncated inside thinking block" in res.issues

    # Bare trailing '<' is not a truncated think tag.
    scanner2 = LineScanner()
    scanner2.feed("温度 <")
    assert scanner2.finish().truncated is False


@pytest.mark.parametrize(
    ("raw", "expected_zh"),
    [
        # Non-think HTML tag before root JSON
        ('<p>{"lines": [{"zh": "你好", "ja": "こんにちは"}]}</p>', ["你好"]),
        # Non-think tag whose body contains '{' before '>'
        ('<x{"lines": [{"zh": "你好", "ja": "こんにちは"}]}', ["你好"]),
        # Tag that starts like '<t' then hits '{'
        ('<t{"lines": [{"zh": "你好", "ja": "こんにちは"}]}', ["你好"]),
        # Think tag with '{' inside attribute, plus non-think tag inside thinking block
        (
            '<think metadata="{a:1}">draft <span class="x">note</span> end</think>'
            '{"lines": [{"zh": "正文", "ja": "本文"}]}',
            ["正文"],
        ),
        # Markdown fence immediately followed by '[' or '{' or prose, or broken fence, or fence then '<'
        ('```json[{"zh": "阵列", "ja": "配列"}]```', ["阵列"]),
        ('```json{"lines": [{"zh": "对象", "ja": "オブジェクト"}]}```', ["对象"]),
        ('```json note\n{"lines": [{"zh": "后置", "ja": "後続"}]}', ["后置"]),
        ('``{"lines": [{"zh": "残围栏", "ja": "テスト"}]}', ["残围栏"]),
        ('```<think>草稿</think>{"lines": [{"zh": "围栏遇标签", "ja": "テスト"}]}', ["围栏遇标签"]),
        # '[' followed by '<think>...' resets ARRAY_OPENING back to BEFORE_ROOT with tag_pending
        ('[<think>草稿</think>{"lines": [{"zh": "方括号后思考", "ja": "テスト"}]}', ["方括号后思考"]),
        # Non-JSON '{' starts before actual JSON object (including '{{' and '{<think>')
        ('{oops} {"lines": [{"zh": "错误花括号后", "ja": "テスト"}]}', ["错误花括号后"]),
        ('{{"lines": [{"zh": "双花括号", "ja": "テスト"}]}', ["双花括号"]),
        ('{<think>draft</think>{"lines": [{"zh": "花括号后思考", "ja": "テスト"}]}', ["花括号后思考"]),
    ],
)
def test_pre_root_tags_fences_and_false_starts(raw: str, expected_zh: list[str]) -> None:
    _, res = _scan_steps(raw)
    assert res.format == "lines"
    assert res.truncated is False
    assert [line.zh for line in res.lines] == expected_zh


def test_empty_root_object_and_trailing_non_think_tags() -> None:
    _, empty_res = _scan_steps("{}")
    assert empty_res.format == "unknown"
    assert empty_res.lines == []
    assert empty_res.truncated is False

    # Non-think tags in trailing text (both closed <br> and unclosed <notthink) must not reset.
    raw = '{"lines": [{"zh": "你好", "ja": "こんにちは"}]} <br> <notthink'
    _, res = _scan_steps(raw)
    assert [line.zh for line in res.lines] == ["你好"]
    assert res.truncated is False
    assert "<br>" in res.trailing_text


def test_orphan_close_think_inside_in_root_resets_scanner() -> None:
    raw = (
        '{"lines": [{"zh": "草稿", "ja": "下書き"} </think>\n'
        '{"lines": [{"zh": "正式回复", "ja": "本番", "emotion": "happy"}]}'
    )
    scanner = LineScanner()
    emitted: list = []
    for i in range(0, len(raw), 3):
        emitted.extend(scanner.feed(raw[i : i + 3]))
    res = scanner.finish()
    assert scanner.orphan_resets == 1
    assert res.format == "lines"
    assert res.truncated is False
    assert [line.zh for line in res.lines] == ["正式回复"]


# =====================================================================
# Non-object elements, malformed root fields, nested tts/other values
# =====================================================================


def test_non_object_elements_with_nested_structures_and_array_close() -> None:
    raw = (
        '{"lines": ['
        '[1, [2, {"k": "v"}]], '
        '123, '
        '"str with \\"quote\\" and \\\\ slash", '
        '{"zh": "第一句", "ja": "一", "emotion": "happy"}, '
        '[9, 8]'
        "]}"
    )
    _, res = _scan_steps(raw)
    assert res.format == "lines"
    assert res.truncated is False
    assert [line.zh for line in res.lines] == ["第一句"]
    assert res.lines[0].ordinal == 3
    skipped = [issue for issue in res.issues if "skipped non-object element" in issue]
    assert len(skipped) == 4

    # Top-level array ending with a non-object element closes the root cleanly.
    raw_top = '[{"zh": "顶层", "ja": "トップ"}, "trailing_non_obj"]'
    _, res_top = _scan_steps(raw_top)
    assert res_top.format == "lines"
    assert res_top.truncated is False
    assert [line.zh for line in res_top.lines] == ["顶层"]
    assert any("skipped non-object element" in issue for issue in res_top.issues)


def test_malformed_tts_and_lines_root_values_and_nested_other_values() -> None:
    # Nested object inside tts + nested object/array in unknown root keys
    raw_nested = (
        '{"meta": {"tags": ["a", ["b"]], "flag": true}, '
        '"tts": {"speed": 1.0, "extra": {"pitch": 0.2}}, '
        '"lines": [{"zh": "正常", "ja": "正常"}]}'
    )
    _, res_nested = _scan_steps(raw_nested)
    assert res_nested.format == "lines"
    assert res_nested.tts == {"speed": 1.0, "extra": {"pitch": 0.2}}
    assert [line.zh for line in res_nested.lines] == ["正常"]

    # Invalid tts JSON inside {...}
    raw_bad_tts_json = '{"tts": {not_valid}, "lines": [{"zh": "保留", "ja": "保持"}]}'
    _, res_bad_tts = _scan_steps(raw_bad_tts_json)
    assert res_bad_tts.tts is None
    assert [line.zh for line in res_bad_tts.lines] == ["保留"]
    assert any("failed to parse tts JSON" in i for i in res_bad_tts.issues)

    # Non-object tts value and non-array lines value
    _, res_tts_str = _scan_steps('{"tts": "gentle", "lines": [{"zh": "你好", "ja": "こんにちは"}]}')
    assert any("tts value must be an object" in i for i in res_tts_str.issues)
    assert [line.zh for line in res_tts_str.lines] == ["你好"]

    _, res_lines_obj = _scan_steps('{"lines": {"zh": "bad"}, "tts": {"speed": 1.0}}')
    assert any("lines value must be an array" in i for i in res_lines_obj.issues)
    assert res_lines_obj.tts == {"speed": 1.0}

    # Abruptly closed empty value before '}'
    _, res_abrupt = _scan_steps('{"meta":}')
    assert res_abrupt.truncated is False
    assert res_abrupt.format == "unknown"


def test_escaped_root_keys_are_decoded() -> None:
    raw = '{"li\\u006ees": [{"zh": "转义键", "ja": "エスケープ"}], "bad\\q": 1}'
    _, res = _scan_steps(raw)
    assert res.format == "lines"
    assert res.truncated is False
    assert [line.zh for line in res.lines] == ["转义键"]


# =====================================================================
# Open-line recovery edge cases
# =====================================================================


def test_open_line_recovery_handles_unparseable_middle_and_speaker_strip() -> None:
    # Middle piece cannot parse even with closing braces, while first and last recover cleanly.
    raw = (
        '{"lines": ['
        '{"zh": "芳乃：他说“早"安", "ja": "よしの：おはよう", "emotion": "happy"}, '
        '{"zh": broken_unparseable_piece, '
        '{"zh": "芳乃：再见。", "ja": "よしの：またね。", "emotion": "gentle"}'
        "]}"
    )
    scanner = LineScanner(speaker_name="芳乃")
    scanner.feed(raw)
    res = scanner.finish()
    assert res.truncated is False
    assert [(line.zh, line.ja) for line in res.lines] == [
        ('他说“早"安', "おはよう"),
        ("再见。", "またね。"),
    ]
    assert any("element never closed" in i for i in res.issues)


def test_open_line_recovery_skips_false_close_markers() -> None:
    # First ']}' is followed by '"' (inside a string), second ']}' is the real closing root.
    raw = (
        '{"lines": ['
        '{"zh": "他说“看这里]}", "ja": "ここを見て", "emotion": "happy"}, '
        '{"zh": "下一句", "ja": "次", "emotion": "gentle"}'
        "]}"
    )
    _, res = _scan_steps(raw)
    assert res.truncated is False
    assert [line.zh for line in res.lines] == ['他说“看这里]}', "下一句"]

    # Body before ']}' does not end with '}' while non-fence trailing text follows -> stays truncated.
    cut_with_text = '{"lines": [{"zh": "她说“x]} extra prose'
    _, res_cut = _scan_steps(cut_with_text)
    assert res_cut.truncated is True
    assert res_cut.lines == []


def test_parse_tts_json_rejects_non_dict_from_loads(monkeypatch) -> None:
    monkeypatch.setattr(line_scanner, "loads_line_json", lambda _: ["not", "a", "dict"])
    scanner = LineScanner()
    scanner.feed('{"tts": {"speed": 1.0}}')
    res = scanner.finish()
    assert res.tts is None
    assert any("tts must be a dict, got list" in i for i in res.issues)
