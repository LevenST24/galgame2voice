"""E2E tests for multi-sentence TTS alignment, stream workers, and finalizer."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from galgame2voice.services.chat_pipelines.line_builder import build_lines
from galgame2voice.services.chat_pipelines.stream_finalizer import (
    SseKeepAlive,
    _StreamRun,
    effective_partial_text,
)
from galgame2voice.services.chat_pipelines.stream_workers import (
    emit_line_audio_locked,
    line_audio_state,
    publish_line,
    settle_chunk,
    try_emit_line_audio,
)


def _make_dummy_run() -> _StreamRun:
    parser = SimpleNamespace(
        reply_generation=1,
        chinese_extracted="第一句。第二句。",
        japanese_extracted="一つ目。二つ目。",
        line_scanner=SimpleNamespace(format="lines"),
    )
    text_pipe = SimpleNamespace(parser=parser)
    tts_pipe = SimpleNamespace()
    llm_pipe = SimpleNamespace()
    return _StreamRun(
        t_start=0.0,
        session_id="sess-e2e",
        stream_gen_id="gen-e2e",
        text_pipe=text_pipe,  # type: ignore[arg-type]
        tts_pipe=tts_pipe,  # type: ignore[arg-type]
        llm_pipe=llm_pipe,  # type: ignore[arg-type]
    )


class _DummyCoordinator:
    acting_menu: dict[str, Any] | None = None
    character_name: str = "艾琳"

    def _line_audio_state(self, run: _StreamRun, index: int) -> dict[str, Any]:
        return line_audio_state(run, index)

    async def _emit_line_audio_locked(self, run: _StreamRun) -> None:
        await emit_line_audio_locked(self, run)

    async def _put_with_cancel(
        self,
        queue: asyncio.Queue,
        item: Any,
        cancel_event: asyncio.Event | None,
        shutdown_event: asyncio.Event,
    ) -> bool:
        if (cancel_event and cancel_event.is_set()) or shutdown_event.is_set():
            return False
        await queue.put(item)
        return True


@pytest.mark.asyncio
async def test_multi_sentence_tts_chunk_alignment_and_ordered_emission() -> None:
    run = _make_dummy_run()
    coord = _DummyCoordinator()

    lines = build_lines("第一句。第二句。", "一つ目。二つ目。", emotion="gentle")
    assert len(lines) == 2

    for line in lines:
        ok = await publish_line(
            coord,
            run,
            line,
            sanitize_act_fn=lambda act, *_args, **_kwargs: dict(act),
        )
        assert ok is True

    # Drain the two 'line' events from event_queue
    ev0 = await run.event_queue.get()
    ev1 = await run.event_queue.get()
    assert ev0["event"] == "line" and ev0["data"]["index"] == 0
    assert ev1["event"] == "line" and ev1["data"]["index"] == 1
    assert ev0["_generation"] == 1

    # Register 2 chunks for line 0 and 1 chunk for line 1
    run.chunk_line_map = {0: 0, 1: 0, 2: 1}
    run.chunk_results = {
        0: {"settled": False, "chunk": None, "error": None},
        1: {"settled": False, "chunk": None, "error": None},
        2: {"settled": False, "chunk": None, "error": None},
    }
    state0 = line_audio_state(run, 0)
    state0["pending"] = 2
    state0["sealed"] = True
    state0["generation"] = 1

    state1 = line_audio_state(run, 1)
    state1["pending"] = 1
    state1["sealed"] = True
    state1["generation"] = 1

    # Settle line 1's chunk first: line 0 is still pending, so nothing emits yet.
    settle_chunk(run, 2, chunk={"audio_url": "/a2.wav", "sentence": "二つ目。"})
    await try_emit_line_audio(coord, run)
    assert run.event_queue.empty()
    assert run.next_line_audio_index == 0

    # Settle one of line 0's chunks: still pending=1, nothing emits.
    settle_chunk(run, 0, chunk={"audio_url": "/a0.wav", "sentence": "一つ目。"})
    await try_emit_line_audio(coord, run)
    assert run.event_queue.empty()

    # Settle final chunk of line 0: both line 0 and line 1 emit in order!
    settle_chunk(run, 1, chunk={"audio_url": "/a1.wav", "sentence": "…"})
    await try_emit_line_audio(coord, run)

    audio_ev0 = await run.event_queue.get()
    audio_ev1 = await run.event_queue.get()
    assert audio_ev0["data"]["line"] == 0
    assert [c["audio_url"] for c in audio_ev0["data"]["chunks"]] == ["/a0.wav", "/a1.wav"]
    assert audio_ev1["data"]["line"] == 1
    assert [c["audio_url"] for c in audio_ev1["data"]["chunks"]] == ["/a2.wav"]
    assert run.next_line_audio_index == 2


@pytest.mark.asyncio
async def test_publish_line_tracks_pose_and_deduplicates_scene() -> None:
    run = _make_dummy_run()
    coord = _DummyCoordinator()

    line0 = {"index": 0, "zh": "你好", "ja": "こんにちは", "act": {"pose": "stand", "scene": "classroom"}}
    line1 = {"index": 1, "zh": "请坐", "ja": "どうぞ", "act": {"scene": "classroom"}}

    await publish_line(coord, run, line0, sanitize_act_fn=lambda act, *_a, **_kw: dict(act))
    await publish_line(coord, run, line1, sanitize_act_fn=lambda act, *_a, **_kw: dict(act))

    assert run.current_pose == "stand"
    assert run.current_scene == "classroom"
    assert "scene" not in run.lines[1]["act"]


def test_stream_finalizer_helpers() -> None:
    keepalive = SseKeepAlive()
    assert str(keepalive) == ": keep-alive\n\n"
    assert keepalive == ": keep-alive\n\n"

    run = _make_dummy_run()
    ch, ja = effective_partial_text(run)
    assert ch == "第一句。第二句。"
    assert ja == "一つ目。二つ目。"
