"""Unit tests for stream_persist_policy, stream_snapshot, line_validation, and stream_affection."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from galgame2voice.services.chat_pipelines.line_validation import (
    aggregate,
    strip_speaker_label,
    validate_line,
)
from galgame2voice.services.chat_pipelines.stream_affection import TurnAffectionSettler
from galgame2voice.services.chat_pipelines.stream_persist_policy import (
    classify_empty_completion_error,
    decide_completion_policy,
    decide_early_exit_policy,
    decide_teardown_policy,
    decide_turn_message_action,
    plan_master_audio_url,
)
from galgame2voice.services.chat_pipelines.stream_snapshot import (
    build_line_audio_event,
    compute_disconnect_snapshot,
    compute_early_exit_snapshot,
    has_meaningful_text,
    new_line_audio_state,
    resolve_line_audio_snapshot_status,
)
from galgame2voice.utils.error_diagnostics import (
    EMPTY_REPLY_CONTENT_FILTERED,
    EMPTY_REPLY_DEFAULT,
    EMPTY_REPLY_STOPPED_ON_LENGTH,
)


def test_plan_master_audio_url_empty_single_and_multi() -> None:
    empty = plan_master_audio_url([])
    assert empty == {
        "needs_concat": False,
        "audio_url": "",
        "fallback_audio_url": "",
        "chunk_paths": [],
    }

    single = plan_master_audio_url([{"audio_url": "/a/1.wav", "local_path": "/tmp/1.wav"}])
    assert single == {
        "needs_concat": False,
        "audio_url": "/a/1.wav",
        "fallback_audio_url": "/a/1.wav",
        "chunk_paths": [],
    }

    multi = plan_master_audio_url(
        [
            {"audio_url": "/a/1.wav", "local_path": "/tmp/1.wav"},
            {"audio_url": "/a/2.wav", "local_path": "/tmp/2.wav"},
        ]
    )
    assert multi["needs_concat"] is True
    assert multi["fallback_audio_url"] == "/a/1.wav"
    assert multi["chunk_paths"] == ["/tmp/1.wav", "/tmp/2.wav"]


def test_classify_empty_completion_error_variants() -> None:
    msg, on_len = classify_empty_completion_error(
        last_finish_reason="content_filter", lines_truncated=False
    )
    assert msg == EMPTY_REPLY_CONTENT_FILTERED
    assert on_len is False

    msg, on_len = classify_empty_completion_error(
        last_finish_reason="MAX_TOKENS", lines_truncated=False
    )
    assert msg == EMPTY_REPLY_STOPPED_ON_LENGTH
    assert on_len is True

    msg, on_len = classify_empty_completion_error(
        last_finish_reason="stop", lines_truncated=False
    )
    assert msg == EMPTY_REPLY_DEFAULT
    assert on_len is False


def test_decide_early_exit_policy_keep_vs_discard_partial() -> None:
    keep = decide_early_exit_policy(
        announced_lines=[{"index": 0, "zh": "你好", "ja": "こんにちは"}],
        line_audio_states={0: new_line_audio_state(0)},
        partial_chinese="你好",
        partial_japanese="こんにちは",
        cancel_flagged=True,
        is_truncation=False,
        persisted_assistant=False,
        has_user_message=True,
        reply_complete=True,
    )
    assert keep["db_action"] == "persist_partial"
    assert keep["emit_truncated_done"] is True
    assert keep["settle_affection"] is True

    discard = decide_early_exit_policy(
        announced_lines=[],
        line_audio_states={},
        partial_chinese="   ",
        partial_japanese="",
        cancel_flagged=True,
        is_truncation=False,
        persisted_assistant=False,
        has_user_message=True,
        reply_complete=False,
    )
    assert discard["db_action"] == "none"
    assert discard["emit_truncated_done"] is True
    assert discard["settle_affection"] is False


def test_decide_completion_and_teardown_policies() -> None:
    assert decide_turn_message_action(full_chinese="", full_japanese="  ") == ("prune_user", False)
    assert decide_turn_message_action(full_chinese="你好", full_japanese="") == ("persist_full", True)

    aborted = decide_completion_policy(
        announced_lines=[],
        line_audio_states={},
        final_chinese="",
        final_japanese="",
        lines_truncated=True,
        cancel_flagged=False,
        last_finish_reason="length",
    )
    assert aborted["abort_empty_reply"] is True
    assert aborted["db_action"] == "prune_user"
    assert aborted["stopped_on_length"] is True

    teardown_keep = decide_teardown_policy(
        announced_lines=[],
        line_audio_states={},
        partial_chinese="半句话",
        partial_japanese="",
        persisted_assistant=False,
        has_user_message=True,
        reply_complete=False,
    )
    assert teardown_keep["db_action"] == "persist_partial"
    assert teardown_keep["settle_affection"] is False

    teardown_prune = decide_teardown_policy(
        announced_lines=[],
        line_audio_states={},
        partial_chinese="",
        partial_japanese="",
        persisted_assistant=False,
        has_user_message=True,
    )
    assert teardown_prune["db_action"] == "prune_user"


def test_stream_snapshot_audio_status_and_disconnect() -> None:
    assert has_meaningful_text("  ", "こんにちは") is True
    assert has_meaningful_text(None, "   ") is False

    state_failed = new_line_audio_state(0)
    state_failed["errors"] = ["timeout", "timeout"]
    status, ev = build_line_audio_event(0, state_failed)
    assert status == "failed"
    assert ev["data"]["error"] == "timeout"

    snap_status, _ = resolve_line_audio_snapshot_status(None, mark_unfinished_failed=True)
    assert snap_status == "failed"

    early = compute_early_exit_snapshot(
        announced_lines=[{"index": 0, "zh": "hi", "ja": ""}],
        line_audio_states={},
        partial_chinese="hi",
        partial_japanese="",
        cancel_flagged=False,
        is_truncation=True,
    )
    assert early["should_persist"] is True
    assert early["snapshot_lines"][0]["audio"]["status"] == "failed"

    disc = compute_disconnect_snapshot(
        announced_lines=[],
        line_audio_states={},
        partial_chinese="",
        partial_japanese="",
        message_persisted=True,
    )
    assert disc["should_persist"] is False


def test_line_validation_and_speaker_label_stripping() -> None:
    dropped, issues = validate_line("not-a-dict", ordinal=0)
    assert dropped is None
    assert "non-object element" in issues[0]

    empty_line, issues = validate_line({"zh": "   ", "ja": ""}, ordinal=1)
    assert empty_line is None
    assert "both zh and ja are empty" in issues

    line, issues = validate_line(
        {
            "chinese": "**真的**吗*脸红*",
            "japanese": "本当？",
            "emotion": "开心",
            "act": {
                "motion": "Head_Shake",
                "move": "close-up",
                "blush": "true",
                "scene": "classroom/day",
                "outfit": "uniform",
            },
        },
        ordinal=2,
    )
    assert line is not None
    assert line.zh == "真的吗（脸红）"
    assert line.emotion == "happy"
    assert line.act == {
        "motion": "head-shake",
        "move": "closeup",
        "blush": True,
        "scene": "classroom/day",
    }
    assert any("outfit" in issue for issue in issues)
    assert aggregate([line]) == ("真的吗（脸红）", "本当？")

    zh, ja = strip_speaker_label("芳乃：早上好", "ムラサメ：おはよう", "芳乃")
    assert zh == "早上好"
    assert ja == "おはよう"


@pytest.mark.asyncio
async def test_turn_affection_settler_settle_and_held_reply() -> None:
    aff_service = MagicMock()
    aff_service.handle_turn_affection = AsyncMock(
        return_value={"emotion": "happy", "affection": 25, "delta": 5}
    )
    settler = TurnAffectionSettler(
        affection_service=aff_service,
        user_id="u1",
        character_id=1,
        user_text="hi",
        character_name="Yoshino",
    )

    res, emo = await settler.settle("hello", "gentle")
    assert emo == "happy"
    assert res["delta"] == 5

    settler.hold_kept_reply("晚安", "おやすみ")
    await settler.settle_held_reply("gentle")
    await settler.settle_held_reply("gentle")
    assert aff_service.handle_turn_affection.await_count == 2

    aff_service.handle_turn_affection = AsyncMock(side_effect=RuntimeError("db down"))
    fallback_res, fallback_emo = await settler.settle("hello", "sad")
    assert fallback_emo == "sad"
    assert fallback_res["emotion"] == "sad"
