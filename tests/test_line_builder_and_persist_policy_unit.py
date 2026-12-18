"""Unit tests for line_builder and stream_persist_policy."""

from __future__ import annotations

import pytest

from galgame2voice.services.chat_pipelines.line_builder import (
    build_lines,
    make_line,
    split_chinese_sentences,
    split_overlong_text,
)
from galgame2voice.services.chat_pipelines.stream_persist_policy import (
    build_assistant_message_create,
    build_completion_done_event,
    classify_empty_completion_error,
    decide_completion_policy,
    decide_early_exit_policy,
    decide_teardown_policy,
    decide_turn_message_action,
    plan_master_audio_url,
)
from galgame2voice.utils.error_diagnostics import (
    EMPTY_REPLY_CONTENT_FILTERED,
    EMPTY_REPLY_DEFAULT,
    EMPTY_REPLY_STOPPED_ON_LENGTH,
)


def test_split_overlong_text_boundaries_and_errors() -> None:
    with pytest.raises(ValueError, match="max_length must be positive"):
        split_overlong_text("abc", max_length=0)

    assert split_overlong_text("", max_length=10) == []
    assert split_overlong_text("short", max_length=10) == ["short"]

    # Splits after terminal punctuation + closing mark
    text = "第一句。”第二句很长很长"
    parts = split_overlong_text(text, max_length=6)
    assert parts[0] == "第一句。”"
    assert "".join(parts) == text

    # Fallback to comma when no terminal punctuation in window
    comma_text = "甲乙丙，丁戊己庚辛"
    assert split_overlong_text(comma_text, max_length=5) == ["甲乙丙，", "丁戊己庚辛"]

    # Hard limit when no punctuation at all
    assert split_overlong_text("abcdefghij", max_length=4) == ["abcd", "efgh", "ij"]


def test_split_chinese_sentences_quotes_and_newlines() -> None:
    assert split_chinese_sentences("") == []
    assert split_chinese_sentences("第一句。\n第二句？！") == ["第一句。", "第二句？！"]
    # Terminal punctuation inside 「」 or "" does not split
    quoted = '她说：「你好！再见。」然后离开了。'
    assert split_chinese_sentences(quoted) == [quoted]
    nested = "「外层『内层。』继续！」下一句。"
    assert split_chinese_sentences(nested) == [nested]


def test_make_line_and_build_lines_pairing() -> None:
    line = make_line(0, "你好", "こんにちは", emotion="happy", with_audio=True)
    assert line["index"] == 0
    assert line["act"] == {}
    assert line["audio"] == {"status": "skipped", "chunks": []}

    assert build_lines("", "") == []

    # Only Chinese
    zh_only = build_lines("第一句。第二句。", "")
    assert [(item["zh"], item["ja"]) for item in zh_only] == [("第一句。", ""), ("第二句。", "")]

    # Only Japanese
    ja_only = build_lines("", "おはよう。元気？")
    assert [(item["zh"], item["ja"]) for item in ja_only] == [("", "おはよう。"), ("", "元気？")]

    # Tail merge when m > n
    merged_zh = build_lines("一。二。三。", "1。2。")
    assert [(item["zh"], item["ja"]) for item in merged_zh] == [("一。", "1。"), ("二。三。", "2。")]

    # Tail merge when n > m
    merged_ja = build_lines("一。", "1。2。")
    assert [(item["zh"], item["ja"]) for item in merged_ja] == [("一。", "1。2。")]


def test_plan_master_audio_url() -> None:
    assert plan_master_audio_url([]) == {
        "needs_concat": False,
        "audio_url": "",
        "fallback_audio_url": "",
        "chunk_paths": [],
    }
    single = plan_master_audio_url([{"audio_url": "/a.wav", "local_path": "a.wav"}])
    assert single["needs_concat"] is False
    assert single["audio_url"] == "/a.wav"

    multi = plan_master_audio_url([
        {"audio_url": "/a.wav", "local_path": "a.wav"},
        {"audio_url": "/b.wav"},
    ])
    assert multi["needs_concat"] is True
    assert multi["fallback_audio_url"] == "/a.wav"
    assert multi["chunk_paths"] == ["a.wav", ""]


def test_classify_empty_completion_error() -> None:
    msg, stopped = classify_empty_completion_error(last_finish_reason="content_filter", lines_truncated=True)
    assert msg == EMPTY_REPLY_CONTENT_FILTERED
    assert stopped is False

    msg2, stopped2 = classify_empty_completion_error(last_finish_reason="MAX_TOKENS", lines_truncated=False)
    assert msg2 == EMPTY_REPLY_STOPPED_ON_LENGTH
    assert stopped2 is True

    msg3, stopped3 = classify_empty_completion_error(last_finish_reason="stop", lines_truncated=False)
    assert msg3 == EMPTY_REPLY_DEFAULT
    assert stopped3 is False


def test_build_assistant_message_create_and_turn_action() -> None:
    dto = build_assistant_message_create(
        session_id="s1",
        content_chinese=None,
        content_japanese=None,
        lines=[],
        audio_url="",
        latency_ms=42,
        reply_to_message_id=None,
    )
    assert dto.content_chinese == ""
    assert dto.content_japanese == ""
    assert dto.lines is None

    assert decide_turn_message_action(full_chinese="  ", full_japanese="") == ("prune_user", False)
    assert decide_turn_message_action(full_chinese="你好", full_japanese="") == ("persist_full", True)


def test_decide_early_exit_completion_and_teardown_policies() -> None:
    # Early exit when already persisted -> none
    res_persisted = decide_early_exit_policy(
        announced_lines=[{"index": 0, "zh": "a", "ja": "b"}],
        line_audio_states={},
        partial_chinese="a",
        partial_japanese="b",
        cancel_flagged=False,
        is_truncation=True,
        persisted_assistant=True,
        has_user_message=True,
        reply_complete=True,
    )
    assert res_persisted["db_action"] == "none"
    assert res_persisted["settle_affection"] is False

    # Completion empty & not cancelled -> abort
    comp_empty = decide_completion_policy(
        announced_lines=[],
        line_audio_states={},
        final_chinese="",
        final_japanese="",
        lines_truncated=False,
        cancel_flagged=False,
        last_finish_reason="length",
    )
    assert comp_empty["abort_empty_reply"] is True
    assert comp_empty["db_action"] == "prune_user"
    assert comp_empty["stopped_on_length"] is True

    # Completion meaningful -> persist_full
    comp_ok = decide_completion_policy(
        announced_lines=[],
        line_audio_states={},
        final_chinese="你好",
        final_japanese="こんにちは",
        lines_truncated=False,
        cancel_flagged=False,
    )
    assert comp_ok["abort_empty_reply"] is False
    assert comp_ok["db_action"] == "persist_full"
    assert comp_ok["settle_affection"] is True

    # Teardown when no user message -> none
    assert (
        decide_teardown_policy(
            announced_lines=[],
            line_audio_states={},
            partial_chinese="hi",
            partial_japanese="",
            persisted_assistant=False,
            has_user_message=False,
        )["db_action"]
        == "none"
    )

    # Teardown with empty partial -> prune_user
    assert (
        decide_teardown_policy(
            announced_lines=[],
            line_audio_states={},
            partial_chinese="",
            partial_japanese="",
            persisted_assistant=False,
            has_user_message=True,
        )["db_action"]
        == "prune_user"
    )


def test_build_completion_done_event_optional_fields() -> None:
    ev = build_completion_done_event(
        full_chinese="中",
        full_japanese="日",
        final_lines=None,
        final_emotion="neutral",
        affection={"score": 1},
        metrics={},
        total_audio_url="",
        chunks=[],
        latency_ms=10,
        tts_params=None,
        persisted_message_id=99,
        telemetry={},
        cancel_flagged=False,
        has_meaningful_content=True,
        lines_truncated=False,
        story_event={"id": "ev1", "title": "T", "choices": ["a", "b"]},
        choices=["  opt1 ", " ", "opt2"],
    )
    data = ev["data"]
    assert data["message_id"] == 99
    assert data["story_event"] == {"id": "ev1", "title": "T"}
    assert data["choices"] == ["opt1", "opt2"]

    ev_minimal = build_completion_done_event(
        full_chinese="",
        full_japanese="",
        final_lines=None,
        final_emotion="neutral",
        affection={},
        metrics={},
        total_audio_url="",
        chunks=[],
        latency_ms=0,
        tts_params=None,
        persisted_message_id=None,
        telemetry={},
        cancel_flagged=False,
        has_meaningful_content=False,
        lines_truncated=False,
        choices=["only_one"],
    )
    assert "message_id" not in ev_minimal["data"]
    assert "choices" not in ev_minimal["data"]
    assert ev_minimal["data"]["truncated"] is True
