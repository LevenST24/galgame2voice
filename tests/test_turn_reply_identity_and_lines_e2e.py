"""E2E tests for turn reply identity, line building, and line validation."""

from __future__ import annotations

import pytest

from galgame2voice.services.chat_pipelines.line_builder import (
    build_lines,
    make_line,
    split_chinese_sentences,
    split_overlong_text,
)
from galgame2voice.services.chat_pipelines.line_validation import (
    _MAX_LINE_TEXT_LEN,
    _act_word,
    _normalize_line_text,
    _resolve_emotion,
    _validate_act_token,
    show_asterisk_actions,
)
from galgame2voice.services.chat_pipelines.reply_contract import (
    extract_reply_choices,
    normalize_reply_choices,
    render_lines_contract,
)


def test_reply_choices_normalization_and_extraction() -> None:
    assert normalize_reply_choices(["  选项A\n", "选项A", "选项B", "", 123]) == [
        "选项A",
        "选项B",
    ]
    assert normalize_reply_choices(["only one"]) == []
    assert normalize_reply_choices(["a" * 81, "ok1", "ok2"], max_chars=80) == ["ok1", "ok2"]

    raw_fenced = (
        "<think>internal reasoning</think>\n"
        "```json\n"
        '{"lines": [], "choices": ["继续追问", "转移话题", "继续追问"]}\n'
        "```"
    )
    assert extract_reply_choices(raw_fenced) == ["继续追问", "转移话题"]
    assert extract_reply_choices('{"lines": []}') == []


def test_render_lines_contract_with_and_without_menu() -> None:
    basic = render_lines_contract(None)
    assert '"lines"' in basic
    assert '"act": {}' in basic

    with_menu = render_lines_contract({"faces": ["smile"], "poses": ["stand", "sit"]})
    assert '"face"' in with_menu
    assert '"pose": "stand"' in with_menu


def test_split_chinese_sentences_and_tail_merge() -> None:
    zh = "她轻声说：「你好！今天天气真好。」\n然后笑了！！"
    sentences = split_chinese_sentences(zh)
    assert sentences == ["她轻声说：「你好！今天天气真好。」", "然后笑了！！"]

    lines_more_zh = build_lines(
        "第一句。第二句。第三句。",
        "一つ目。",
        emotion="happy",
        with_audio=True,
    )
    assert len(lines_more_zh) == 1
    assert lines_more_zh[0]["zh"] == "第一句。第二句。第三句。"
    assert lines_more_zh[0]["ja"] == "一つ目。"
    assert lines_more_zh[0]["emotion"] == "happy"
    assert lines_more_zh[0]["audio"] == {"status": "skipped", "chunks": []}

    lines_more_ja = build_lines("第一句。", "一つ目。二つ目。", emotion="gentle")
    assert len(lines_more_ja) == 1
    assert lines_more_ja[0]["zh"] == "第一句。"
    assert lines_more_ja[0]["ja"] == "一つ目。二つ目。"


def test_split_overlong_text_bounds() -> None:
    with pytest.raises(ValueError, match="positive"):
        split_overlong_text("abc", max_length=0)

    assert split_overlong_text("", max_length=10) == []
    assert split_overlong_text("short", max_length=10) == ["short"]

    long_text = "第一句。第二句，第三句，第四句。"
    parts = split_overlong_text(long_text, max_length=8)
    assert all(len(p) <= 8 for p in parts)
    assert "".join(parts) == long_text


def test_line_validation_text_emotion_and_act() -> None:
    issues: list[str] = []
    normalized = _normalize_line_text("*脸红* **真的**吗", "zh", issues)
    assert normalized == "（脸红） 真的吗"
    assert issues == []

    oversized = "a" * (_MAX_LINE_TEXT_LEN + 25)
    capped = _normalize_line_text(oversized, "ja", issues)
    assert len(capped) == _MAX_LINE_TEXT_LEN
    assert any("capped" in item for item in issues)

    assert show_asterisk_actions("*点头*") == "（点头）"

    emotion_issues: list[str] = []
    assert _resolve_emotion("开心", "gentle", emotion_issues) == "happy"
    assert _resolve_emotion("unknown_mood", "gentle", emotion_issues) == "gentle"
    assert len(emotion_issues) == 1

    assert _act_word("Head_Shake", ("head-shake", "nod")) == "head-shake"
    assert _act_word("close-up", ("closeup",)) == "closeup"

    act: dict[str, str] = {}
    act_issues: list[str] = []
    _validate_act_token("face", "smile", act, act_issues)
    _validate_act_token("pose", "bad/pose", act, act_issues)
    assert act == {"face": "smile"}
    assert len(act_issues) == 1


def test_make_line_preserves_index_and_emotion() -> None:
    line = make_line(2, "太好了！", "よかった！", emotion="gentle")
    assert line["index"] == 2
    assert line["zh"] == "太好了！"
    assert line["ja"] == "よかった！"
    assert line["emotion"] in {"gentle", "happy"}
    assert line["act"] == {}
