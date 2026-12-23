"""Integration tests for TTS scheduler coalescing, priority, cancellation, and backpressure."""

from __future__ import annotations

import asyncio
import io
import wave
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_scheduler import (
    TtsPriority,
    TtsScheduler,
    get_tts_scheduler,
)
from galgame2voice.services.tts_service import TtsService


def _make_wav_bytes(duration_sec: float = 0.05, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = max(1, int(duration_sec * sample_rate))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * n_frames)
    return buf.getvalue()


@pytest.fixture
async def clean_scheduler():
    scheduler = get_tts_scheduler()
    await scheduler.aclose()
    scheduler.reset_metrics()
    yield scheduler
    await scheduler.aclose()
    scheduler.reset_metrics()


@pytest.fixture
async def tts_env(tmp_path: Path, clean_scheduler: TtsScheduler):
    ref_audio = tmp_path / "ref.wav"
    ref_audio.write_bytes(_make_wav_bytes(0.1))

    cache_mgr = TtsCacheManager(
        cache_dir=tmp_path / "cache",
        db_path=str(tmp_path / "tts.db"),
        max_cache_mb=10,
    )
    client = MagicMock()
    service = TtsService(
        client=client,
        audio_dir=tmp_path / "audio",
        cache_manager=cache_mgr,
        db_path=str(tmp_path / "tts.db"),
    )
    service._populate_voice_profile_opts = AsyncMock(side_effect=lambda o: o)
    service._validate_queued_cache_identity = AsyncMock()
    base_opts: dict[str, Any] = {
        "voice_profile_id": 1,
        "ref_audio_path": str(ref_audio),
        "prompt_text": "hello",
        "prompt_lang": "en",
        "text_lang": "en",
    }
    yield service, client, cache_mgr, base_opts, clean_scheduler
    await cache_mgr.aclose()


@pytest.mark.asyncio
async def test_single_flight_coalesces_duplicate_concurrent_synthesis(tts_env):
    """Multiple concurrent identical synthesize() calls invoke the mocked engine only once."""
    service, client, _cache_mgr, base_opts, _scheduler = tts_env
    expected_wav = _make_wav_bytes(0.08)
    started = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def _mock_synthesize(text: str, options: dict[str, Any] | None = None) -> bytes:
        nonlocal call_count
        call_count += 1
        started.set()
        await release.wait()
        return expected_wav

    client.synthesize = AsyncMock(side_effect=_mock_synthesize)

    tasks = [
        asyncio.create_task(service.synthesize("Coalesce this sentence.", options=dict(base_opts)))
        for _ in range(5)
    ]
    await started.wait()
    await asyncio.sleep(0.02)
    release.set()

    results = await asyncio.gather(*tasks)
    assert call_count == 1
    assert all(r == expected_wav for r in results)


@pytest.mark.asyncio
async def test_priority_ordering_and_generation_cancellation(clean_scheduler: TtsScheduler):
    """HIGH priority tasks preempt queued LOW/NORMAL tasks; cancel_generation drops stale tasks."""
    gate = asyncio.Event()
    order: list[str] = []

    async def _blocker() -> str:
        await gate.wait()
        order.append("blocker")
        return "blocker"

    async def _job(name: str) -> str:
        order.append(name)
        return name

    t_blocker = asyncio.create_task(
        clean_scheduler.schedule(_blocker, priority=TtsPriority.NORMAL, generation_id="gen-0")
    )
    await asyncio.sleep(0.01)

    t_low = asyncio.create_task(
        clean_scheduler.schedule(lambda: _job("low"), priority=TtsPriority.LOW, generation_id="gen-stale")
    )
    t_normal = asyncio.create_task(
        clean_scheduler.schedule(lambda: _job("normal"), priority=TtsPriority.NORMAL, generation_id="gen-stale")
    )
    t_high = asyncio.create_task(
        clean_scheduler.schedule(lambda: _job("high"), priority=TtsPriority.HIGH, generation_id="gen-active")
    )
    await asyncio.sleep(0.01)

    cancelled = clean_scheduler.cancel_generation("gen-stale")
    assert cancelled == 2

    gate.set()
    assert await t_blocker == "blocker"
    assert await t_high == "high"
    with pytest.raises(asyncio.CancelledError):
        await t_low
    with pytest.raises(asyncio.CancelledError):
        await t_normal

    assert order == ["blocker", "high"]


@pytest.mark.asyncio
async def test_burst_queue_backpressure_and_stream_cancellation(clean_scheduler: TtsScheduler):
    """Bounded stream queue applies backpressure without dropping chunks and cleans up on abort."""
    produced = 0
    consumed: list[bytes] = []

    async def _burst_stream():
        nonlocal produced
        for idx in range(40):
            produced += 1
            yield f"chunk-{idx}".encode("ascii")

    stream = clean_scheduler.schedule_stream(_burst_stream, priority=TtsPriority.HIGH, generation_id="gen-stream")
    try:
        async for chunk in stream:
            consumed.append(chunk)
            if len(consumed) == 5:
                break
    finally:
        await stream.aclose()
    # The job unwinds over up to four turns of the loop. Count turns, not time: on a busy machine
    # one slow turn used up a fixed pause before the last of them ran.
    for _ in range(20):
        await asyncio.sleep(0)

    assert len(consumed) == 5
    assert produced < 40
    assert clean_scheduler.active_streams == 0
    assert clean_scheduler.cancelled_streams >= 1


@pytest.mark.asyncio
async def test_error_fan_out_to_all_single_flight_waiters(clean_scheduler: TtsScheduler):
    """When the leader synthesis fails, all coalesced SingleFlight waiters receive the exception."""
    started = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def _failing_synth() -> bytes:
        nonlocal call_count
        call_count += 1
        started.set()
        await release.wait()
        raise RuntimeError("GPU OOM during synthesis")

    tasks = [
        asyncio.create_task(clean_scheduler.single_flight.execute("err-key", _failing_synth))
        for _ in range(4)
    ]
    await started.wait()
    await asyncio.sleep(0.02)
    release.set()

    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert len(outcomes) == 4
    for outcome in outcomes:
        assert isinstance(outcome, RuntimeError)
        assert "GPU OOM" in str(outcome)
    assert call_count == 1
