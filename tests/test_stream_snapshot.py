"""Pure unit tests for stream_snapshot calculations across all four terminal states."""

from __future__ import annotations

from types import SimpleNamespace

from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.stream_snapshot import (
    build_early_done_event,
    build_final_tts_params,
    build_line_audio_event,
    clean_audio_chunks,
    compute_completion_snapshot,
    compute_disconnect_snapshot,
    compute_early_exit_snapshot,
    new_line_audio_state,
    resolve_line_audio_snapshot_status,
)


def _line(index, zh, ja, emotion="gentle", act=None):
    return {"index": index, "zh": zh, "ja": ja, "emotion": emotion, "act": act or {}}


def _statuses(lines):
    return [line["audio"]["status"] for line in lines]


def test_build_line_audio_event_statuses():
    chunk = {"index": 0, "line": 0, "sentence": "一番です。", "audio_url": "/audio/0.wav"}
    failed = {**new_line_audio_state(2), "errors": ["TTS error", "TTS error", "Timeout"]}
    assert build_line_audio_event(0, {**new_line_audio_state(0), "chunks": [chunk]}) == (
        "ready", {"event": "line_audio", "data": {"line": 0, "status": "ready", "chunks": [chunk]}})
    assert build_line_audio_event(1, new_line_audio_state(1)) == (
        "skipped", {"event": "line_audio", "data": {"line": 1, "status": "skipped", "chunks": []}})
    assert build_line_audio_event(2, failed) == (
        "failed", {"event": "line_audio", "data": {"line": 2, "status": "failed", "chunks": [], "error": "TTS error; Timeout"}})


def test_completion_snapshot_mixed_statuses():
    announced_lines = [
        _line(0, "第一句。", "一番です。", "happy", {"pose": "a"}), _line(1, "（点头）", ""),
        _line(2, "第三句。", "三番です。"), _line(3, "第四句。", "……", "calm"), _line(4, "第五句。", "五番です。", "sad"),
    ]
    chunk0 = {"index": 0, "line": 0, "sentence": "一番です。", "audio_url": "/audio/0.wav"}
    chunk2 = {"index": 1, "line": 2, "sentence": "三番です。", "audio_url": "/audio/2.wav"}
    line_audio_states = {
        0: {**new_line_audio_state(0), "status": "ready", "emitted": True, "chunks": [chunk0]},
        1: {**new_line_audio_state(1), "status": "skipped", "emitted": True, "chunks": []},
        2: {**new_line_audio_state(2), "chunks": [chunk2]},
        3: {**new_line_audio_state(3), "chunks": [], "errors": []},
        4: {**new_line_audio_state(4), "chunks": [], "errors": ["synth failed"]},
    }
    snap = compute_completion_snapshot(
        announced_lines=announced_lines, line_audio_states=line_audio_states,
        final_chinese="第一句。（点头）第三句。第四句。第五句。", final_japanese="一番です。三番です。……五番です。",
        lines_truncated=False,
    )
    assert snap["has_reply"] is True and snap["lines_truncated"] is False
    assert _statuses(snap["final_lines"]) == ["ready", "skipped", "ready", "skipped", "failed"]
    assert snap["final_lines"][0]["audio"]["chunks"] == [chunk0]
    assert snap["final_lines"][2]["audio"]["chunks"] == [chunk2]

    empty_snap = compute_completion_snapshot(announced_lines=[], line_audio_states={}, final_chinese="  ",
                                             final_japanese="", lines_truncated=True)
    assert empty_snap["has_reply"] is False and empty_snap["lines_truncated"] is True
    assert empty_snap["final_lines"] == []


def _early(announced_lines, states, zh, ja, *, cancel_flagged=False, is_truncation=False):
    return compute_early_exit_snapshot(announced_lines=announced_lines, line_audio_states=states, partial_chinese=zh,
                                       partial_japanese=ja, cancel_flagged=cancel_flagged, is_truncation=is_truncation)


def test_early_exit_snapshot_on_truncation_and_early_done_event():
    announced_lines = [_line(0, "已就绪。", "準備完了。"), _line(1, "（沉默）", "……"), _line(2, "合成中。", "合成中。")]
    chunk0 = {"index": 0, "line": 0, "sentence": "準備完了。", "audio_url": "/audio/0.wav"}
    states = {
        0: {**new_line_audio_state(0), "status": "ready", "emitted": True, "chunks": [chunk0]},
        1: {**new_line_audio_state(1), "status": "skipped", "emitted": True, "chunks": []},
        2: {**new_line_audio_state(2), "sealed": True, "pending": 1, "chunks": []},
    }
    early = _early(announced_lines, states, "已就绪。（沉默）合成中。", "準備完了。……合成中。", is_truncation=True)
    assert early["emit_truncated_done"] is True and early["should_persist"] is True
    assert _statuses(early["snapshot_lines"]) == ["ready", "skipped", "failed"]

    fatal_err = _early(announced_lines, states, "已就绪。", "準備完了。")
    assert fatal_err["emit_truncated_done"] is False and fatal_err["should_persist"] is False
    assert _statuses(fatal_err["snapshot_lines"]) == ["ready", "skipped", "failed"]

    assert build_early_done_event(
        partial_chinese=early["partial_chinese"], partial_japanese=early["partial_japanese"],
        snapshot_lines=early["snapshot_lines"], reply_format="lines", message_id=42,
    ) == {"event": "done", "data": {
        "truncated": True, "chinese": "已就绪。（沉默）合成中。", "japanese": "準備完了。……合成中。",
        "lines": early["snapshot_lines"], "reply_format": "lines", "message_id": 42,
    }}
    assert build_early_done_event(partial_chinese="早安。", partial_japanese="おはよう。", snapshot_lines=[])["data"]["lines"] is None


def test_early_exit_snapshot_on_user_cancellation():
    cancelled = _early([_line(0, "", "日本語のみ。")], {0: new_line_audio_state(0)}, "", "", cancel_flagged=True)
    assert cancelled["emit_truncated_done"] is True and cancelled["should_persist"] is True
    assert cancelled["snapshot_lines"][0]["audio"]["status"] == "failed"

    empty_cancelled = _early([], {}, "   ", "", cancel_flagged=True)
    assert empty_cancelled["emit_truncated_done"] is True and empty_cancelled["should_persist"] is False
    assert empty_cancelled["snapshot_lines"] == []


def test_disconnect_snapshot_persistence_rules():
    announced = ([_line(0, "断线前的话。", "切断前の言葉。")], {0: new_line_audio_state(0)})
    precomputed = [{"index": 0, "zh": "已算好", "ja": "計算済み", "audio": {"status": "ready", "chunks": []}}]

    def disconnect(lines_and_states, zh, ja, persisted=False, **kwargs):
        lines, states = lines_and_states
        return compute_disconnect_snapshot(announced_lines=lines, line_audio_states=states, partial_chinese=zh,
                                           partial_japanese=ja, message_persisted=persisted, **kwargs)

    for zh, ja in (("断线前的话。", "切断前の言葉。"), ("  ", "")):
        snap = disconnect(announced, zh, ja)
        assert snap["should_persist"] is True
        assert _statuses(snap["snapshot_lines"]) == ["failed"]
    for args in ((announced, "断线前的话。", "切断前の言葉。"), (([], {}), "", None)):
        reused = disconnect(*args, persisted_lines=precomputed)
        assert reused["should_persist"] is True and reused["snapshot_lines"] is precomputed
    for snap in (disconnect(announced, "断线前的话。", "切断前の言葉。", persisted=True), disconnect(([], {}), "  ", "")):
        assert snap["should_persist"] is False and snap["snapshot_lines"] is None


def test_stream_coordinator_delegation_consistency():
    raw_chunks = [{"index": 0, "line": 0, "sentence": "一番です。", "audio_url": "/audio/0.wav", "local_path": "/tmp/0.wav"}]
    for inc_line in (False, True):
        assert StreamCoordinator._clean_audio_chunks(raw_chunks, include_line=inc_line) == clean_audio_chunks(raw_chunks, include_line=inc_line)
    parser = SimpleNamespace(tts_speed=1.1, tts_temperature=0.8, tts_emotion="happy")
    assert StreamCoordinator._build_final_tts_params(parser, True) == build_final_tts_params(parser, True)
    assert StreamCoordinator._build_final_tts_params(SimpleNamespace(tts_speed=None, tts_temperature=None, tts_emotion=None), True) is None
    assert resolve_line_audio_snapshot_status(None, mark_unfinished_failed=True) == ("failed", [])
