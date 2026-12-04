"""Pure unit tests for stream_persist_policy across all four terminal states."""

from __future__ import annotations

import array
import math
import wave
from pathlib import Path
from types import SimpleNamespace
import pytest

from galgame2voice.database.models import MessageCreate
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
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
from galgame2voice.services.chat_pipelines.stream_snapshot import new_line_audio_state
from galgame2voice.utils.error_diagnostics import (
    EMPTY_REPLY_CONTENT_FILTERED,
    EMPTY_REPLY_DEFAULT,
    EMPTY_REPLY_STOPPED_ON_LENGTH,
)


def _sample_lines_and_states() -> tuple[list[dict], dict[int, dict], dict]:
    announced_lines = [
        {"index": 0, "zh": "第一句。", "ja": "一番です。", "emotion": "gentle", "act": {"pose": "normal"}},
        {"index": 1, "zh": "第二句。", "ja": "二番です。", "emotion": "happy", "act": {}},
    ]
    chunk0 = {"index": 0, "line": 0, "sentence": "一番です。", "audio_url": "/audio/chunk_0.wav"}
    line_audio_states = {
        0: {**new_line_audio_state(0), "sealed": True, "pending": 0, "emitted": True, "status": "ready", "chunks": [chunk0]},
        1: {**new_line_audio_state(1), "sealed": True, "pending": 1, "chunks": []},
    }
    return announced_lines, line_audio_states, chunk0


_UNSET = object()


def _early_exit(
    announced_lines,
    line_audio_states,
    partial_chinese: str,
    partial_japanese: str,
    *,
    cancel_flagged: bool = False,
    is_truncation: bool = False,
):
    return decide_early_exit_policy(
        announced_lines=announced_lines,
        line_audio_states=line_audio_states,
        partial_chinese=partial_chinese,
        partial_japanese=partial_japanese,
        cancel_flagged=cancel_flagged,
        is_truncation=is_truncation,
        persisted_assistant=False,
        has_user_message=True,
    )


def _teardown(
    announced_lines,
    line_audio_states,
    partial_chinese: str,
    partial_japanese: str,
    *,
    persisted_assistant: bool = False,
    has_user_message: bool = True,
    persisted_lines=_UNSET,
):
    kwargs = {} if persisted_lines is _UNSET else {"persisted_lines": persisted_lines}
    return decide_teardown_policy(
        announced_lines=announced_lines,
        line_audio_states=line_audio_states,
        partial_chinese=partial_chinese,
        partial_japanese=partial_japanese,
        persisted_assistant=persisted_assistant,
        has_user_message=has_user_message,
        **kwargs,
    )


def _build_done_event(final_lines: list[dict], **overrides):
    params = {
        "full_chinese": "你好。",
        "full_japanese": "こんにちは。",
        "final_lines": final_lines,
        "reply_format": "lines",
        "final_emotion": "gentle",
        "affection": {"score": 55},
        "metrics": {},
        "total_audio_url": "/audio/0.wav",
        "chunks": [],
        "latency_ms": 100,
        "tts_params": None,
        "persisted_message_id": 88,
        "telemetry": {},
        "cancel_flagged": False,
        "has_meaningful_content": True,
        "lines_truncated": False,
    }
    params.update(overrides)
    return build_completion_done_event(**params)


def test_normal_completion_persists_once_and_settles_affection_once():
    """Terminal state 1a: Normal completion saves full message once, settles affection once, teardown is no-op."""
    announced_lines = [
        {"index": 0, "zh": "早安。", "ja": "おはよう。", "emotion": "gentle", "act": {}},
    ]
    chunk0 = {"index": 0, "line": 0, "sentence": "おはよう。", "audio_url": "/audio/0.wav"}
    states = {
        0: {**new_line_audio_state(0), "sealed": True, "pending": 0, "emitted": True, "status": "ready", "chunks": [chunk0]},
    }

    main_policy = decide_completion_policy(
        announced_lines=announced_lines,
        line_audio_states=states,
        final_chinese="早安。",
        final_japanese="おはよう。",
        lines_truncated=False,
        cancel_flagged=False,
        last_finish_reason="stop",
    )
    assert main_policy["abort_empty_reply"] is False
    assert main_policy["db_action"] == "persist_full"
    assert main_policy["concat_audio"] is True
    assert main_policy["record_metrics"] is True
    assert main_policy["settle_affection"] is True
    assert main_policy["empty_error_text"] is None
    assert main_policy["stopped_on_length"] is False
    assert main_policy["final_lines"][0]["audio"] == {"status": "ready", "chunks": [chunk0]}
    assert main_policy["persisted_lines"] == main_policy["final_lines"]

    # Simulate DB commit updating persisted_assistant=True, then entering finally teardown
    teardown_policy = _teardown(
        announced_lines, states, "早安。", "おはよう。",
        persisted_assistant=True, persisted_lines=main_policy["persisted_lines"],
    )
    assert teardown_policy["db_action"] == "none"
    assert teardown_policy["settle_affection"] is False

    saves = sum(1 for p in (main_policy, teardown_policy) if p["db_action"] in ("persist_full", "persist_partial"))
    settlements = sum(1 for p in (main_policy, teardown_policy) if p["settle_affection"])
    assert saves == 1
    assert settlements == 1


@pytest.mark.parametrize(
    ("finish_reason", "lines_truncated", "expected_text", "expected_stopped"),
    [
        ("SAFETY", False, EMPTY_REPLY_CONTENT_FILTERED, False),
        ("content_filter", True, EMPTY_REPLY_CONTENT_FILTERED, False),
        ("sensitive", False, EMPTY_REPLY_CONTENT_FILTERED, False),
        ("length", False, EMPTY_REPLY_STOPPED_ON_LENGTH, True),
        ("MAX_TOKENS", False, EMPTY_REPLY_STOPPED_ON_LENGTH, True),
        ("stop", True, EMPTY_REPLY_STOPPED_ON_LENGTH, True),
        ("stop", False, EMPTY_REPLY_DEFAULT, False),
        (None, False, EMPTY_REPLY_DEFAULT, False),
    ],
)
def test_empty_completion_aborts_prunes_user_and_never_settles_affection(
    finish_reason: str | None,
    lines_truncated: bool,
    expected_text: str,
    expected_stopped: bool,
):
    """Terminal state 1b: Empty uncancelled completion classifies error, prunes user, skips concat & affection."""
    err_text, stopped = classify_empty_completion_error(
        last_finish_reason=finish_reason,
        lines_truncated=lines_truncated,
    )
    assert (err_text, stopped) == (expected_text, expected_stopped)

    main_policy = decide_completion_policy(
        announced_lines=[],
        line_audio_states={},
        final_chinese="   ",
        final_japanese="\n",
        lines_truncated=lines_truncated,
        cancel_flagged=False,
        last_finish_reason=finish_reason,
    )
    assert main_policy["abort_empty_reply"] is True
    assert main_policy["db_action"] == "prune_user"
    assert main_policy["concat_audio"] is False
    assert main_policy["record_metrics"] is False
    assert main_policy["settle_affection"] is False
    assert main_policy["empty_error_text"] == expected_text
    assert main_policy["stopped_on_length"] is expected_stopped

    # Cancelled turn with only whitespace reaching completion path does not emit empty_reply error,
    # still prunes orphaned user message and does not settle affection.
    cancelled_blank = decide_completion_policy(
        announced_lines=[{"index": 0, "zh": "   ", "ja": "", "emotion": "gentle", "act": {}}],
        line_audio_states={0: new_line_audio_state(0)},
        final_chinese="   ",
        final_japanese="",
        lines_truncated=False,
        cancel_flagged=True,
        last_finish_reason="stop",
    )
    assert cancelled_blank["abort_empty_reply"] is False
    assert cancelled_blank["db_action"] == "prune_user"
    assert cancelled_blank["settle_affection"] is False


def test_truncation_and_stream_error_persist_at_most_once_without_affection():
    """Terminal state 2: Truncation persists in early exit; fatal error defers single persist to teardown."""
    announced_lines, states, _ = _sample_lines_and_states()

    # Case A: Stream truncation with partial content
    trunc_main = _early_exit(announced_lines, states, "第一句。第二句。", "一番です。二番です。", is_truncation=True)
    assert trunc_main["db_action"] == "persist_partial"
    assert trunc_main["emit_truncated_done"] is True
    assert trunc_main["audio_url"] == ""
    assert trunc_main["settle_affection"] is False

    trunc_teardown = _teardown(
        announced_lines, states, "第一句。第二句。", "一番です。二番です。",
        persisted_assistant=True, persisted_lines=trunc_main["persisted_lines"],
    )
    assert trunc_teardown["db_action"] == "none"
    assert trunc_teardown["settle_affection"] is False

    # Case B: Non-truncation stream error with partial text -> early exit does not persist; teardown persists once
    err_main = _early_exit(announced_lines, states, "第一句。", "一番です。")
    assert err_main["db_action"] == "none"
    assert err_main["emit_truncated_done"] is False
    assert err_main["settle_affection"] is False
    assert err_main["persisted_lines"] is not None

    err_teardown = _teardown(
        announced_lines, states, "第一句。", "一番です。",
        persisted_lines=err_main["persisted_lines"],
    )
    assert err_teardown["db_action"] == "persist_partial"
    assert err_teardown["lines"] is err_main["persisted_lines"]
    assert err_teardown["audio_url"] == ""
    assert err_teardown["settle_affection"] is False


def test_user_cancellation_persists_partial_or_prunes_empty_without_affection():
    """Terminal state 3: User cancellation persists partial once, or prunes user in teardown if empty."""
    announced_lines, states, _ = _sample_lines_and_states()

    # Cancelled with partial content
    cancel_main = _early_exit(announced_lines, states, "第一句。", "一番です。", cancel_flagged=True)
    assert cancel_main["db_action"] == "persist_partial"
    assert cancel_main["emit_truncated_done"] is True
    assert cancel_main["settle_affection"] is False

    cancel_teardown = _teardown(
        announced_lines, states, "第一句。", "一番です。",
        persisted_assistant=True, persisted_lines=cancel_main["persisted_lines"],
    )
    assert cancel_teardown["db_action"] == "none"
    assert cancel_teardown["settle_affection"] is False

    # Cancelled before any text or lines were produced
    empty_cancel_main = _early_exit([], {}, "", "   ", cancel_flagged=True)
    assert empty_cancel_main["db_action"] == "none"
    assert empty_cancel_main["emit_truncated_done"] is True
    assert empty_cancel_main["settle_affection"] is False

    empty_cancel_teardown = _teardown(
        [], {}, "", "   ", persisted_lines=empty_cancel_main["persisted_lines"],
    )
    assert empty_cancel_teardown["db_action"] == "prune_user"
    assert empty_cancel_teardown["settle_affection"] is False


def test_client_disconnect_teardown_policy_rules():
    """Terminal state 4: Abrupt disconnect goes directly to decide_teardown_policy."""
    announced_lines, states, _ = _sample_lines_and_states()

    # Meaningful partial text -> persist_partial
    disc_partial = _teardown(announced_lines, states, "断线前的话。", "切断前の言葉。")
    assert disc_partial["db_action"] == "persist_partial"
    assert disc_partial["content_chinese"] == "断线前的话。"
    assert disc_partial["content_japanese"] == "切断前の言葉。"
    assert disc_partial["audio_url"] == ""
    assert disc_partial["settle_affection"] is False
    assert disc_partial["lines"] is not None

    # Announced lines with blank partial text -> persist_partial (aligned with early exit)
    disc_lines_only = _teardown(announced_lines, states, "  ", None)
    assert disc_lines_only["db_action"] == "persist_partial"
    assert disc_lines_only["content_chinese"] == "  "
    assert disc_lines_only["content_japanese"] == ""
    assert disc_lines_only["audio_url"] == ""
    assert disc_lines_only["settle_affection"] is False
    assert disc_lines_only["lines"] is not None and len(disc_lines_only["lines"]) == 2
    assert disc_lines_only["lines"][0]["audio"]["status"] == "ready"
    assert disc_lines_only["lines"][1]["audio"]["status"] == "failed"

    # Non-truncation stream error with announced lines only -> teardown reuses persisted_lines
    err_lines_only_main = _early_exit(announced_lines, states, "", None)
    assert err_lines_only_main["db_action"] == "none"
    assert err_lines_only_main["persisted_lines"] is not None
    err_lines_only_teardown = _teardown(
        announced_lines, states, "", None, persisted_lines=err_lines_only_main["persisted_lines"],
    )
    assert err_lines_only_teardown["db_action"] == "persist_partial"
    assert err_lines_only_teardown["lines"] is err_lines_only_main["persisted_lines"]
    assert err_lines_only_teardown["settle_affection"] is False

    # No meaningful text and no lines -> prune_user
    disc_empty = _teardown([], {}, "  ", "")
    assert disc_empty["db_action"] == "prune_user"
    assert disc_empty["lines"] is None
    assert disc_empty["settle_affection"] is False

    # No user message -> none
    disc_no_user = _teardown(announced_lines, states, "断线前的话。", "切断前の言葉。", has_user_message=False)
    assert disc_no_user["db_action"] == "none"
    assert disc_no_user["lines"] is None
    assert disc_no_user["settle_affection"] is False


def test_interrupted_policies_preserve_ready_line_audio_and_keep_master_audio_empty():
    """Interrupted turns retain meaningful text and completed line 0 audio while marking pending line 1 failed."""
    announced_lines, states, chunk0 = _sample_lines_and_states()

    trunc_policy = _early_exit(announced_lines, states, "第一句。第二句。", "一番です。二番です。", is_truncation=True)
    cancel_policy = _early_exit(announced_lines, states, "第一句。第二句。", "一番です。二番です。", cancel_flagged=True)
    disconnect_policy = _teardown(announced_lines, states, "第一句。第二句。", "一番です。二番です。")

    for policy in (trunc_policy, cancel_policy, disconnect_policy):
        assert policy["db_action"] == "persist_partial"
        assert policy["content_chinese"] == "第一句。第二句。"
        assert policy["content_japanese"] == "一番です。二番です。"
        assert policy["audio_url"] == ""
        assert policy["settle_affection"] is False
        lines = policy["lines"]
        assert len(lines) == 2
        assert lines[0]["audio"] == {"status": "ready", "chunks": [chunk0]}
        assert lines[1]["audio"] == {"status": "failed", "chunks": []}


def test_master_audio_concat_plan():
    """Verifies 0, 1, and multi-chunk master audio planning."""
    assert plan_master_audio_url([]) == {
        "needs_concat": False,
        "audio_url": "",
        "fallback_audio_url": "",
        "chunk_paths": [],
    }

    single = [{"index": 0, "audio_url": "/audio/only.wav", "local_path": "/tmp/only.wav"}]
    assert plan_master_audio_url(single) == {
        "needs_concat": False,
        "audio_url": "/audio/only.wav",
        "fallback_audio_url": "/audio/only.wav",
        "chunk_paths": [],
    }

    multi = [
        {"index": 0, "audio_url": "/audio/c0.wav", "local_path": "/tmp/c0.wav"},
        {"index": 1, "audio_url": "/audio/c1.wav", "local_path": "/tmp/c1.wav"},
    ]
    assert plan_master_audio_url(multi) == {
        "needs_concat": True,
        "audio_url": "",
        "fallback_audio_url": "/audio/c0.wav",
        "chunk_paths": ["/tmp/c0.wav", "/tmp/c1.wav"],
    }


def test_message_create_turn_action_and_completion_done_event_builders():
    """Verifies MessageCreate DTO, turn action helper, done event payload, and package exports."""
    assert decide_turn_message_action(full_chinese="你好", full_japanese="") == ("persist_full", True)
    assert decide_turn_message_action(full_chinese="  ", full_japanese="こんにちは") == ("persist_full", True)
    assert decide_turn_message_action(full_chinese="  ", full_japanese=None) == ("prune_user", False)

    lines = [
        {
            "index": 0,
            "zh": "你好。",
            "ja": "こんにちは。",
            "emotion": "gentle",
            "act": {},
            "audio": {
                "status": "ready",
                "chunks": [{"index": 0, "line": 0, "audio_url": "/audio/0.wav", "sentence": "こんにちは。"}],
            },
        }
    ]
    msg = build_assistant_message_create(
        session_id="sess_1",
        content_chinese="你好。",
        content_japanese="こんにちは。",
        lines=lines,
        audio_url="/audio/full.wav",
        latency_ms=320,
        reply_to_message_id=7,
    )
    assert isinstance(msg, MessageCreate)
    assert msg.session_id == "sess_1"
    assert msg.role == "assistant"
    assert msg.content_chinese == "你好。"
    assert msg.content_japanese == "こんにちは。"
    assert msg.audio_url == "/audio/full.wav"
    assert msg.latency_ms == 320
    assert msg.reply_to_message_id == 7
    assert msg.lines is not None and msg.lines[0]["zh"] == "你好。"
    assert (
        build_assistant_message_create(
            session_id="sess_1",
            content_chinese="纯文本兜底",
            content_japanese=None,
            lines=[],
            audio_url="",
            latency_ms=10,
            reply_to_message_id=7,
        ).lines
        is None
    )

    done_no_id = _build_done_event(
        lines,
        affection={"score": 55, "emotion": "gentle"},
        metrics={"ttft_ms": 120.0},
        total_audio_url="/audio/full.wav",
        chunks=[{"index": 0, "line": 0, "audio_url": "/audio/0.wav", "sentence": "こんにちは。"}],
        latency_ms=320,
        tts_params={"speed": 1.0, "temperature": 0.8, "emotion": "gentle", "adaptive_enabled": True},
        persisted_message_id=None,
        telemetry={"turn_id": "sess_1"},
    )
    assert done_no_id["event"] == "done"
    assert "message_id" not in done_no_id["data"]
    assert done_no_id["data"]["truncated"] is False
    assert done_no_id["data"]["audio_url"] == "/audio/full.wav"
    assert done_no_id["data"]["total_audio_url"] == "/audio/full.wav"

    done_cancelled = _build_done_event(lines, cancel_flagged=True)
    assert done_cancelled["data"]["message_id"] == 88
    assert done_cancelled["data"]["truncated"] is True

    done_lines_trunc = _build_done_event(
        lines, total_audio_url="", persisted_message_id=89, lines_truncated=True,
    )
    assert done_lines_trunc["data"]["truncated"] is True

    done_empty_lines = _build_done_event(
        [],
        full_chinese="早安。",
        full_japanese="おはよう。",
        reply_format="plain",
        persisted_message_id=90,
    )
    assert done_empty_lines["data"]["lines"] is None

@pytest.mark.asyncio
async def test_coordinator_concat_audio_chunks_delegates_to_plan(tmp_path: Path):
    """StreamCoordinator._concat_audio_chunks follows plan_master_audio_url and falls back safely.

    No pause is inserted between chunks even when the options name one: each chunk
    already ends with the engine's own fragment_interval silence.
    """
    calls: list[tuple[list[str], Path, float]] = []

    def make_coord(concat_fn, tts_options=None):
        coord = StreamCoordinator.__new__(StreamCoordinator)
        coord.tts_options = tts_options
        coord.tts_service = SimpleNamespace(audio_dir=tmp_path)
        coord.concat_wav_fn = concat_fn
        return coord

    coord_ok = make_coord(
        lambda paths, out, pause: (calls.append((paths, out, pause)) or True),
        tts_options={"pause_duration": 0.75},
    )
    assert await coord_ok._concat_audio_chunks([]) == ""
    assert await coord_ok._concat_audio_chunks([{"audio_url": "/audio/single.wav"}]) == "/audio/single.wav"
    assert calls == []

    multi = [
        {"audio_url": "/audio/0.wav", "local_path": str(tmp_path / "0.wav")},
        {"audio_url": "/audio/1.wav", "local_path": str(tmp_path / "1.wav")},
    ]
    master_url = await coord_ok._concat_audio_chunks(multi)
    assert master_url.startswith("/audio/full_") and master_url.endswith(".wav")
    assert len(calls) == 1
    assert calls[0][0] == [str(tmp_path / "0.wav"), str(tmp_path / "1.wav")]
    assert calls[0][2] == 0.0

    coord_false = make_coord(lambda *_: False)
    assert await coord_false._concat_audio_chunks(multi) == "/audio/0.wav"

    def raise_err(*_):
        raise OSError("synthetic disk full")

    coord_exc = make_coord(raise_err)
    assert await coord_exc._concat_audio_chunks(multi) == "/audio/0.wav"



def test_stopped_reply_with_finished_text_settles_affection_once():
    """A reply stopped while only its voice was pending is kept and counted once."""
    announced_lines, states, _ = _sample_lines_and_states()
    common = dict(announced_lines=announced_lines, line_audio_states=states,
                  partial_chinese="第一句。", partial_japanese="一番です。", reply_complete=True)

    stopped = decide_early_exit_policy(**common, cancel_flagged=True, is_truncation=False,
                                       persisted_assistant=False, has_user_message=True)
    assert stopped["db_action"] == "persist_partial"
    assert stopped["settle_affection"] is True
    after_stop = decide_teardown_policy(**common, persisted_assistant=True, has_user_message=True)
    assert after_stop["settle_affection"] is False

    disconnected = decide_teardown_policy(**common, persisted_assistant=False, has_user_message=True)
    assert disconnected["db_action"] == "persist_partial"
    assert disconnected["settle_affection"] is True


def _engine_chunk(path: Path, speech_s: float, sr: int, trailing_s: float) -> None:
    """Writes a speech-like burst followed by the zeros GPT-SoVITS api_v2 appends to every fragment."""
    n = int(sr * speech_s)
    samples = array.array("h")
    for i in range(n):
        env = math.sin(math.pi * i / n) ** 0.5
        samples.append(int(0.6 * 32767 * env * math.sin(2 * math.pi * 220 * i / sr)))
    samples.extend([0] * int(sr * trailing_s))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(samples.tobytes())


@pytest.mark.asyncio
async def test_master_wav_keeps_engine_sentence_pause_instead_of_doubling_it(tmp_path: Path):
    """A whole-reply master WAV replays from LOG with the same gaps live playback has."""
    sr, frag = 32000, 0.3
    chunks = []
    for i, speech_s in enumerate((0.9, 0.7, 1.1)):
        p = tmp_path / f"chunk_{i}.wav"
        _engine_chunk(p, speech_s, sr, frag)
        chunks.append({"index": i, "audio_url": f"/audio/{p.name}", "local_path": str(p), "sentence": "x"})

    coord = StreamCoordinator.__new__(StreamCoordinator)
    coord.tts_options = {"ai_adaptive_voice": True}
    coord.tts_service = SimpleNamespace(audio_dir=tmp_path)
    coord.concat_wav_fn = None
    master_url = await coord._concat_audio_chunks(chunks)
    assert master_url.startswith("/audio/full_")

    with wave.open(str(tmp_path / master_url.rsplit("/", 1)[1])) as w:
        samples = array.array("h")
        samples.frombytes(w.readframes(w.getnframes()))
    gaps, run = [], 0
    for v in samples:
        if abs(v) < 33:
            run += 1
        else:
            if run >= 0.05 * sr:
                gaps.append(run / sr)
            run = 0
    # Live playback plays the chunks back to back: each gap is the chunk's own trailing pause.
    assert len(gaps) == 2
    assert all(abs(g - frag) < 0.05 for g in gaps), gaps
