"""Audio snapshot status on cancel: finished audio stays ready, errors stay failed, non-vocal is skipped.

Every stream step and wait is bounded (3s) with timeout-safe cleanup so a stall fails fast.
"""

from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid
import wave

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator

DEFAULT_FRAME_COUNT = 80


def create_synthetic_wav(directory, prefix="chunk", frame_count=DEFAULT_FRAME_COUNT):
    directory.mkdir(parents=True, exist_ok=True)
    wav_path = directory / f"{prefix}_{uuid.uuid4().hex[:8]}.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(struct.pack(f"<{frame_count}h", *(0 for _ in range(frame_count))))
    return wav_path


def read_wav_properties(path):
    with wave.open(str(path), "rb") as wf:
        return wf.getnchannels(), wf.getsampwidth(), wf.getnframes()


async def consume_stream_bounded(stream, *, until_line0=False, close_on_exit=True):
    events = []
    try:
        while True:
            try:
                ev = await asyncio.wait_for(stream.__anext__(), timeout=3.0)
            except StopAsyncIteration:
                break
            events.append(ev)
            if until_line0 and ev.get("event") == "line" and ev.get("data", {}).get("index") == 0:
                break
    finally:
        if close_on_exit:
            await asyncio.wait_for(stream.aclose(), timeout=3.0)
    return events


@pytest.fixture
async def coordinator_setup(tmp_path):
    database = tmp_path / "test_snapshot.db"
    await init_db(database)
    async with get_db(database) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(session_id="snap_session", role="user", content_chinese="你好"))

    def make_coordinator(*, tokens_fn, synthesize_fn, cancel_event):
        coord = StreamCoordinator(
            adapter=SimpleNamespace(stream_chat=tokens_fn, api_key="synthetic_key"), messages=[],
            model_name="test_model", actual_provider_id="synthetic_provider", session_id="snap_session", prompt="你好",
            user_msg=user_msg, tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize_fn)),
            db_path=str(database), metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
            affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
            concat_wav_fn=lambda *args: True, cancel_event=cancel_event, reply_format="lines",
        )
        return coord, database

    return make_coordinator


def _make_lines_tokens(*pairs, cancel_event):
    """Lines-format JSON that then waits for cancel."""

    async def tokens(*args, **kwargs):
        yield '{"lines": ['
        for idx, (zh, ja) in enumerate(pairs):
            comma = "," if idx < len(pairs) - 1 else ""
            yield f'{{"zh": "{zh}", "ja": "{ja}", "emotion": "gentle", "act": {{}}}}{comma}'
        yield "]}"
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=3.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

    return tokens


async def _run_until_line0_then_drain(coord, database, after_line0):
    stream = coord.stream()
    try:
        events = await consume_stream_bounded(stream, until_line0=True, close_on_exit=False)
        assert any(e.get("event") == "line" for e in events), "Line 0 should be announced"
        await after_line0()
        await consume_stream_bounded(stream)
    finally:
        await asyncio.wait_for(stream.aclose(), timeout=3.0)
    async with get_db(database) as conn:
        assistant_msgs = [m for m in await crud.get_recent_messages(conn, "snap_session") if m.role == "assistant"]
    assert len(assistant_msgs) == 1, "Assistant partial message should be persisted"
    return assistant_msgs[0].lines


async def test_completed_unemitted_audio_is_ready_on_cancel(coordinator_setup, tmp_path):
    """Audio fully synthesized before cancel, whose line_audio frame was never sent, is persisted ready."""
    cancel_event, line0_announced, chunk0_settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    created_wav_path = None
    tokens = _make_lines_tokens(("第一句。", "一番です。"), ("第二句。", "二番です。"), cancel_event=cancel_event)

    async def synth_mock(sentence, **kwargs):
        nonlocal created_wav_path
        if "一番" in sentence:
            await asyncio.wait_for(line0_announced.wait(), timeout=3.0)
            created_wav_path = create_synthetic_wav(tmp_path, kwargs.get("filename_prefix", "chunk_0"))
            return f"/audio/{created_wav_path.name}", created_wav_path, {}
        try:  # Line 1 is cancelled or pending
            await asyncio.wait_for(cancel_event.wait(), timeout=3.0)
            wav_1 = create_synthetic_wav(tmp_path, "chunk_1")
            return f"/audio/{wav_1.name}", wav_1, {}
        except (asyncio.TimeoutError, asyncio.CancelledError) as err:
            raise asyncio.CancelledError() from err

    coord, database = coordinator_setup(tokens_fn=tokens, synthesize_fn=synth_mock, cancel_event=cancel_event)
    # Cancel exactly after line 0 is settled so its line_audio SSE cannot be emitted.
    orig_settle = coord._settle_chunk

    def settle_and_cancel(run, chunk_index, **kwargs):
        res = orig_settle(run, chunk_index, **kwargs)
        if chunk_index == 0:
            chunk0_settled.set()
            cancel_event.set()
        return res

    coord._settle_chunk = settle_and_cancel

    async def after_line0():
        line0_announced.set()
        await asyncio.wait_for(chunk0_settled.wait(), timeout=3.0)

    persisted_lines = await _run_until_line0_then_drain(coord, database, after_line0)
    assert persisted_lines is not None and len(persisted_lines) >= 1
    line0 = persisted_lines[0]
    assert line0["audio"]["chunks"], "Line 0 should have chunks"
    assert line0["audio"]["status"] == "ready", f"Line 0 status was '{line0['audio']['status']}', expected 'ready'"
    resolved_file = tmp_path / line0["audio"]["chunks"][0]["audio_url"].removeprefix("/audio/")
    assert await asyncio.to_thread(resolved_file.is_file), f"Expected audio file to exist on disk: {resolved_file}"
    if created_wav_path is not None:
        assert resolved_file.name == created_wav_path.name
    assert await asyncio.to_thread(read_wav_properties, resolved_file) == (1, 2, DEFAULT_FRAME_COUNT)


async def test_audio_with_error_is_failed_on_cancel(coordinator_setup):
    cancel_event, line0_announced = asyncio.Event(), asyncio.Event()

    async def synth_mock(sentence, **kwargs):
        await asyncio.wait_for(line0_announced.wait(), timeout=3.0)
        cancel_event.set()
        raise RuntimeError("Synthetic synthesis failure")

    coord, database = coordinator_setup(tokens_fn=_make_lines_tokens(("失败句。", "失败です。"), cancel_event=cancel_event),
                                        synthesize_fn=synth_mock, cancel_event=cancel_event)

    async def after_line0():
        line0_announced.set()

    lines = await _run_until_line0_then_drain(coord, database, after_line0)
    assert lines[0]["audio"]["status"] == "failed"


async def test_nonvocal_line_is_skipped_on_cancel(coordinator_setup, tmp_path):
    cancel_event = asyncio.Event()

    async def synth_mock(sentence, **kwargs):
        wav_path = create_synthetic_wav(tmp_path, "chunk_nonvocal")
        return f"/audio/{wav_path.name}", wav_path, {}

    coord, database = coordinator_setup(tokens_fn=_make_lines_tokens(("……", "……"), cancel_event=cancel_event),
                                        synthesize_fn=synth_mock, cancel_event=cancel_event)

    async def after_line0():
        cancel_event.set()

    # Settled with chunks=[] and errors=[] before cancel: skipped, never failed.
    lines = await _run_until_line0_then_drain(coord, database, after_line0)
    assert lines[0]["audio"]["status"] == "skipped"
