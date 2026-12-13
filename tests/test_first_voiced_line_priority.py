"""The reply's first voiced line is the one on stage, even after a silent opening line.

A reply that opens with a silent line ("……", a stage cue) has nothing to play,
so its first voiced line is what the player waits on. It must be scheduled at
HIGH priority like any other reply's first line, not behind another session's
pre-generated lines.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.tts_scheduler import TtsPriority, TtsScheduler


async def _run_turn(tmp_path: Path, token_chunks: tuple[str, ...], synthesize) -> None:
    database = tmp_path / "priority.db"
    await init_db(database)
    async with get_db(database) as conn:
        user_msg = await crud.add_message(
            conn, MessageCreate(session_id="priority_session", role="user", content_chinese="你好"),
        )

    async def tokens(*args, **kwargs):
        for chunk in token_chunks:
            yield chunk

    coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic_key"),
        messages=[],
        model_name="test_model",
        actual_provider_id="synthetic_provider",
        session_id="priority_session",
        prompt="你好",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=synthesize),
        db_path=str(database),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        cancel_event=None,
        reply_format="lines",
    )
    stream = coord.stream()
    try:
        while True:
            try:
                await asyncio.wait_for(stream.__anext__(), timeout=3.0)
            except StopAsyncIteration:
                break
    finally:
        await asyncio.wait_for(stream.aclose(), timeout=3.0)


@pytest.mark.asyncio
async def test_first_voiced_line_after_silent_opening_is_high_priority(tmp_path: Path):
    synthesize = AsyncMock(return_value=("/audio/cache/x.wav", tmp_path / "x.wav", 512))
    await _run_turn(tmp_path, (
        '{"lines": [',
        '{"zh": "……", "ja": "……", "emotion": "shy", "act": {}},',
        '{"zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {}},',
        '{"zh": "今天也加油吧。", "ja": "今日も頑張ろうね。", "emotion": "happy", "act": {}}',
        "]}",
    ), synthesize)

    calls = synthesize.await_args_list
    assert [c.args[0] for c in calls] == ["おはよう。", "今日も頑張ろうね。"]
    priorities = [TtsPriority.from_options(c.kwargs["options"]) for c in calls]
    assert priorities == [TtsPriority.HIGH, TtsPriority.NORMAL]


@pytest.mark.asyncio
async def test_first_voiced_line_runs_before_another_sessions_prefetch():
    busy_pipe = TtsStreamPipeline(SimpleNamespace(), "chat_busy")
    busy_pipe.prepare_chunk_options({}, None, 0, "はい。")
    prefetch = busy_pipe.prepare_chunk_options({}, None, 1, "それでね。")

    new_pipe = TtsStreamPipeline(SimpleNamespace(), "chat_new")
    # Chunk 0 of the new reply was a silent "……" and never reached the engine.
    on_stage = new_pipe.prepare_chunk_options({}, None, 1, "おはよう。")

    scheduler = TtsScheduler()
    order: list[str] = []
    gate = asyncio.Event()

    async def blocker():
        await gate.wait()

    def job(name):
        async def run():
            order.append(name)
        return run

    running = asyncio.create_task(scheduler.schedule(blocker, priority=TtsPriority.HIGH))
    await asyncio.sleep(0)
    jobs = [
        asyncio.create_task(scheduler.schedule(job("prefetch"), priority=TtsPriority.from_options(prefetch))),
        asyncio.create_task(scheduler.schedule(job("on_stage"), priority=TtsPriority.from_options(on_stage))),
    ]
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.wait_for(asyncio.gather(running, *jobs), timeout=3.0)
    await scheduler.aclose()
    assert order == ["on_stage", "prefetch"]
