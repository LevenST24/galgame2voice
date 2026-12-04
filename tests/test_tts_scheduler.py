import asyncio
import io
import struct
import wave
from pathlib import Path
from typing import AsyncGenerator, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from galgame2voice.services.gpt_sovits_client import GptSovitsClient, _safe_resolve_path
from galgame2voice.services.tts_scheduler import (
    SingleFlightCoordinator,
    TtsPriority,
    TtsScheduler,
    get_tts_scheduler,
)


@pytest.fixture
async def scheduler():
    sched = TtsScheduler()
    sched.reset_metrics()
    yield sched
    await sched.aclose()


async def _block_worker(scheduler):
    gate = asyncio.Event()

    async def blocker():
        await gate.wait()
        return "blocker"

    task = asyncio.create_task(scheduler.schedule(blocker, priority=TtsPriority.NORMAL))
    await asyncio.sleep(0.02)  # let the worker pick up the blocker
    return gate, task


@pytest.mark.asyncio
async def test_scheduler_priority_ordering(scheduler):
    execution_order: List[str] = []
    gate, block_task = await _block_worker(scheduler)

    async def make_task(name: str):
        execution_order.append(name)
        return name

    futures = [
        asyncio.create_task(scheduler.schedule(lambda n=name: make_task(n), priority=priority))
        for name, priority in (("low", TtsPriority.LOW), ("normal", TtsPriority.NORMAL), ("high", TtsPriority.HIGH))
    ]
    await asyncio.sleep(0.02)
    gate.set()
    await block_task
    await asyncio.gather(*futures)
    assert execution_order == ["high", "normal", "low"]


@pytest.mark.asyncio
async def test_schedule_stream_metrics_tracking(scheduler):
    gate = asyncio.Event()

    async def slow_stream() -> AsyncGenerator[bytes, None]:
        yield b"first"
        await gate.wait()
        yield b"second"

    stream_gen = scheduler.schedule_stream(slow_stream, priority=TtsPriority.NORMAL)
    assert await anext(stream_gen) == b"first"
    assert scheduler.active_streams == 1
    gate.set()
    assert await anext(stream_gen) == b"second"
    with pytest.raises(StopAsyncIteration):
        await anext(stream_gen)

    assert scheduler.active_streams == 0
    metrics = scheduler.get_metrics()
    assert metrics["active_streams"] == 0
    assert metrics["cancelled_streams"] == 0
    assert scheduler.avg_queue_wait_time >= 0.0


@pytest.mark.asyncio
async def test_schedule_stream_cancel_queued_generation(scheduler):
    gate, _ = await _block_worker(scheduler)
    received = []

    async def stream_fn() -> AsyncGenerator[bytes, None]:
        yield b"chunk"

    async def run_consumer():
        async for c in scheduler.schedule_stream(stream_fn, generation_id="test_gen_123"):
            received.append(c)

    consumer_task = asyncio.create_task(run_consumer())
    await asyncio.sleep(0.02)
    assert scheduler.cancel_generation("test_gen_123") >= 1
    gate.set()
    await consumer_task
    assert received == []
    assert scheduler.cancelled_streams >= 1


@pytest.mark.asyncio
async def test_schedule_stream_cancel_active_stream(scheduler):
    stream_running = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def endless_stream() -> AsyncGenerator[bytes, None]:
        try:
            stream_running.set()
            while True:
                await asyncio.sleep(0.01)
                yield b"tick"
        finally:
            cleaned_up.set()

    async def consume():
        async for _ in scheduler.schedule_stream(endless_stream, generation_id="test_gen_active"):
            pass

    consume_task = asyncio.create_task(consume())
    await stream_running.wait()
    assert scheduler.cancel_generation("test_gen_active") >= 1
    await consume_task
    try:
        await asyncio.wait_for(cleaned_up.wait(), timeout=0.2)
    except asyncio.TimeoutError:
        pass
    assert cleaned_up.is_set()
    assert scheduler.cancelled_streams >= 1
    assert scheduler.active_streams == 0


@pytest.mark.asyncio
async def test_schedule_stream_caller_abort(scheduler):
    cleaned_up = asyncio.Event()

    async def infinite_stream() -> AsyncGenerator[bytes, None]:
        try:
            while True:
                await asyncio.sleep(0.01)
                yield b"data"
        finally:
            cleaned_up.set()

    count = 0
    async for _ in scheduler.schedule_stream(infinite_stream):
        count += 1
        if count >= 3:
            break
    await asyncio.sleep(0.05)
    assert cleaned_up.is_set()
    assert scheduler.active_streams == 0
    assert scheduler.cancelled_streams >= 1


def _generate_synthetic_wav_bytes(duration_s: float = 3.5, sample_rate: int = 32000, amplitude: int = 12000) -> bytes:
    samples = [int(amplitude * 0.5 * (1.0 if (i // 72) % 2 == 0 else -1.0)) for i in range(int(duration_s * sample_rate))]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_true_streaming_pipelining_and_early_lock_release():
    client = GptSovitsClient(server="http://127.0.0.1:9880")
    client.is_healthy = True
    client.current_refer_audio = "dummy_ref.wav"
    client.current_refer_text = "プロンプト"
    audible_wav = _generate_synthetic_wav_bytes(duration_s=3.5)
    chunk_size = 4096
    upstream_chunks = [audible_wav[i:i + chunk_size] for i in range(0, len(audible_wav), chunk_size)]
    assert len(upstream_chunks) >= 5
    upstream_finished = False

    class MockAsyncResponse:
        status_code = 200
        headers = {"content-type": "audio/wav"}

        def raise_for_status(self):
            pass

        async def aiter_bytes(self, *args, **kwargs):
            nonlocal upstream_finished
            for chunk in upstream_chunks:
                await asyncio.sleep(0.02)
                yield chunk
            upstream_finished = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    client._http_client = MagicMock()
    client._http_client.stream = lambda *args, **kwargs: MockAsyncResponse()

    chunks_received = []
    async for chunk in client.stream_tts(
        "こんにちは",
        options={"_pre_resolved": True, "ref_audio_path": "dummy_ref.wav", "prompt_text": "テスト"},
        chunk_size=chunk_size,
    ):
        chunks_received.append(chunk)
        if len(chunks_received) == 1:
            assert not upstream_finished, "Chunk 0 should be delivered BEFORE upstream finished all chunks"

    assert upstream_finished
    assert len(chunks_received) == len(upstream_chunks)
    assert b"".join(chunks_received) == audible_wav
    assert not client.lock.locked(), "Inference lock must be released after stream completion"


@pytest.mark.asyncio
async def test_single_flight_coordinator_coalescing():
    coordinator = SingleFlightCoordinator()
    call_count = 0

    async def expensive_synthesis():
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.05)
        return b"SYNTHESIZED_WAV_BYTES"

    results = await asyncio.gather(*[coordinator.execute("shared_cache_key_xyz", expensive_synthesis) for _ in range(10)])
    assert results == [b"SYNTHESIZED_WAV_BYTES"] * 10
    assert call_count == 1


def test_safe_resolve_path():
    assert isinstance(_safe_resolve_path("test_audio.wav"), Path)
    with patch.object(Path, "resolve", side_effect=PermissionError("Access denied")):
        fallback_p = _safe_resolve_path("forbidden_audio.wav")
        assert isinstance(fallback_p, Path)
        assert str(fallback_p).endswith("forbidden_audio.wav")


@pytest.mark.asyncio
async def test_voice_manager_warmup_uses_low_priority():
    from galgame2voice.services.voice_manager import VoiceManager

    mock_client = MagicMock(spec=GptSovitsClient)
    mock_client.check_health = AsyncMock(return_value={"connected": True})
    mock_client.switch_voice_profile = AsyncMock(return_value=True)
    mock_client.synthesize = AsyncMock(return_value=b"RIFF...")
    mock_client.current_refer_audio = "dummy.wav"
    mock_client.current_gpt_weights = None
    mock_client.current_sovits_weights = None
    vm = VoiceManager(gpt_sovits_client_or_server=mock_client)
    vm.active_profile = MagicMock(
        id=99, prompt_lang="ja", text_lang="ja", ref_audio_path="ref.wav", prompt_text="prompt"
    )
    vm.active_profile.name = "WarmupChar"
    scheduler = get_tts_scheduler()
    try:
        with patch.object(scheduler, "schedule", wraps=scheduler.schedule) as spy_schedule:
            assert await vm.warmup_current_profile() is True
            assert spy_schedule.called
            _, kwargs = spy_schedule.call_args
            assert kwargs.get("priority") == TtsPriority.LOW
            assert "warmup_99" in kwargs.get("task_id", "")
    finally:
        await vm.aclose()


@pytest.mark.asyncio
async def test_scheduler_and_single_flight_loop_rebind():
    sf = SingleFlightCoordinator()
    sched = TtsScheduler()
    try:
        assert await sf.execute("test_key", AsyncMock(return_value="res_1")) == "res_1"
        # Simulate a loop change by clearing the bound loop.
        sf._loop = None
        sf._lock = None
        assert await sf.execute("test_key_2", AsyncMock(return_value="res_2")) == "res_2"
        sched._loop = None
        assert await sched.schedule(AsyncMock(return_value="sched_ok")) == "sched_ok"
    finally:
        await sched.aclose()
