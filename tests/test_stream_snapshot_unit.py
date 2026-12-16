"""Unit tests for galgame2voice.services.chat_pipelines.stream_snapshot."""

from __future__ import annotations

from types import SimpleNamespace

from galgame2voice.services.chat_pipelines.stream_snapshot import (
    build_early_done_event,
    build_final_tts_params,
    build_line_audio_event,
    clean_audio_chunks,
    compute_completion_snapshot,
    compute_disconnect_snapshot,
    compute_early_exit_snapshot,
    has_meaningful_text,
    new_line_audio_state,
    resolve_line_audio_snapshot_status,
    snapshot_lines_with_audio,
)


def test_has_meaningful_text() -> None:
    assert has_meaningful_text("", "") is False
    assert has_meaningful_text(None, "   \n\t ") is False
    assert has_meaningful_text("你好", "") is True
    assert has_meaningful_text("", "こんにちは") is True


def test_new_line_audio_state_and_build_line_audio_event() -> None:
    state = new_line_audio_state(2)
    assert state == {
        "line": 2,
        "sealed": False,
        "pending": 0,
        "chunks": [],
        "errors": [],
        "emitted": False,
        "status": None,
    }

    status_skip, ev_skip = build_line_audio_event(2, state)
    assert status_skip == "skipped"
    assert ev_skip == {"event": "line_audio", "data": {"line": 2, "status": "skipped", "chunks": []}}

    state["chunks"] = [{"index": 0, "audio_url": "/a.wav"}]
    status_ready, ev_ready = build_line_audio_event(2, state)
    assert status_ready == "ready"
    assert ev_ready["data"]["chunks"] == [{"index": 0, "audio_url": "/a.wav"}]

    state["errors"] = ["err1", "err1", "err2"]
    status_fail, ev_fail = build_line_audio_event(2, state)
    assert status_fail == "failed"
    assert ev_fail["data"]["error"] == "err1; err2"


def test_resolve_line_audio_snapshot_status_branches() -> None:
    assert resolve_line_audio_snapshot_status(None, mark_unfinished_failed=False) == ("skipped", [])
    assert resolve_line_audio_snapshot_status(None, mark_unfinished_failed=True) == ("failed", [])

    assert resolve_line_audio_snapshot_status({"emitted": True, "status": "ready", "chunks": [{"id": 1}]}) == (
        "ready",
        [{"id": 1}],
    )
    assert resolve_line_audio_snapshot_status({"sealed": True, "pending": 0, "errors": [], "chunks": []}) == (
        "skipped",
        [],
    )
    assert resolve_line_audio_snapshot_status(
        {"sealed": False, "pending": 1, "chunks": []},
        mark_unfinished_failed=True,
    ) == ("failed", [])
    assert resolve_line_audio_snapshot_status(
        {"sealed": False, "pending": 1, "errors": ["boom"], "chunks": []},
        mark_unfinished_failed=False,
    ) == ("failed", [])


def test_snapshot_lines_with_audio_and_clean_audio_chunks() -> None:
    announced = [{"index": 0, "chinese": "hi"}, {"index": 1, "chinese": "bye"}]
    states = {0: {"emitted": True, "status": "ready", "chunks": [{"index": 0}]}}
    snap = snapshot_lines_with_audio(announced, states, mark_unfinished_failed=True)
    assert snap[0]["audio"] == {"status": "ready", "chunks": [{"index": 0}]}
    assert snap[1]["audio"] == {"status": "failed", "chunks": []}

    raw_chunks = [{"audio_url": "/u.wav", "sentence": "s", "local_path": "/tmp/x", "is_cached": True, "line": 3}]
    assert clean_audio_chunks(raw_chunks, include_line=False) == [{"index": 0, "audio_url": "/u.wav", "sentence": "s"}]
    assert clean_audio_chunks(raw_chunks, include_line=True) == [
        {"index": 0, "audio_url": "/u.wav", "sentence": "s", "line": 3}
    ]


def test_build_final_tts_params() -> None:
    empty_parser = SimpleNamespace(tts_speed=None, tts_temperature=None, tts_emotion=None)
    assert build_final_tts_params(empty_parser, True) is None

    active_parser = SimpleNamespace(tts_speed=1.1, tts_temperature=None, tts_emotion="happy")
    assert build_final_tts_params(active_parser, 1) == {
        "speed": 1.1,
        "temperature": None,
        "emotion": "happy",
        "adaptive_enabled": True,
    }


def test_early_exit_and_early_done_event() -> None:
    snap = compute_early_exit_snapshot(
        announced_lines=[],
        line_audio_states={},
        partial_chinese="  ",
        partial_japanese=None,
        cancel_flagged=False,
        is_truncation=True,
    )
    assert snap["has_partial"] is False
    assert snap["should_persist"] is False
    assert snap["emit_truncated_done"] is False

    snap_cancel = compute_early_exit_snapshot(
        announced_lines=[{"index": 0, "chinese": "a"}],
        line_audio_states={},
        partial_chinese="a",
        partial_japanese="",
        cancel_flagged=True,
        is_truncation=False,
    )
    assert snap_cancel["has_partial"] is True
    assert snap_cancel["emit_truncated_done"] is True
    assert snap_cancel["should_persist"] is True

    ev = build_early_done_event(
        partial_chinese=None,
        partial_japanese="ja",
        snapshot_lines=[],
        message_id=99,
        truncated=True,
    )
    assert ev == {
        "event": "done",
        "data": {
            "truncated": True,
            "chinese": "",
            "japanese": "ja",
            "lines": None,
            "reply_format": "lines",
            "message_id": 99,
        },
    }


def test_compute_completion_and_disconnect_snapshots() -> None:
    comp = compute_completion_snapshot(
        announced_lines=[{"index": 0, "chinese": "hi"}],
        line_audio_states={0: {"sealed": True, "pending": 0, "chunks": []}},
        final_chinese=None,
        final_japanese="ja",
        lines_truncated=True,
    )
    assert comp["has_reply"] is True
    assert comp["final_chinese"] == ""
    assert comp["lines_truncated"] is True
    assert comp["final_lines"][0]["audio"]["status"] == "skipped"

    already_saved = compute_disconnect_snapshot(
        announced_lines=[{"index": 0}],
        line_audio_states={},
        partial_chinese="hi",
        partial_japanese="",
        message_persisted=True,
    )
    assert already_saved["should_persist"] is False
    assert already_saved["snapshot_lines"] is None

    empty_disc = compute_disconnect_snapshot(
        announced_lines=[],
        line_audio_states={},
        partial_chinese="  ",
        partial_japanese=None,
        message_persisted=False,
    )
    assert empty_disc["should_persist"] is False

    unsaved_disc = compute_disconnect_snapshot(
        announced_lines=[{"index": 0, "chinese": "hi"}],
        line_audio_states={},
        partial_chinese="hi",
        partial_japanese="",
        message_persisted=False,
    )
    assert unsaved_disc["should_persist"] is True
    assert unsaved_disc["snapshot_lines"][0]["audio"]["status"] == "failed"
