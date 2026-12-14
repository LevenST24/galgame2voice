"""Unit tests for galgame2voice.services.chat_pipelines.audio_concat (T05 Phase 6)."""

from __future__ import annotations

import array
import os
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from galgame2voice.services.chat_pipelines.audio_concat import (
    _concat_wav,
    concat_audio_chunks,
    concat_wav_files,
)
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from tests.helpers.audio import write_test_wav


def _read_wav_frames(path: Path) -> tuple[tuple[int, int, int], int, array.array]:
    with wave.open(str(path), "rb") as wf:
        params = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
        n_frames = wf.getnframes()
        samples = array.array("h")
        samples.frombytes(wf.readframes(n_frames))
    return params, n_frames, samples


@pytest.mark.asyncio
async def test_concat_audio_chunks_empty_list_returns_empty(tmp_path: Path):
    audio_dir = tmp_path / "audio"
    os.makedirs(audio_dir, exist_ok=True)
    called = False

    def spy_concat(*_args):
        nonlocal called
        called = True
        return True

    assert await concat_audio_chunks([], audio_dir=audio_dir, concat_fn=spy_concat) == ""
    assert not called
    assert os.listdir(audio_dir) == []


@pytest.mark.asyncio
async def test_concat_audio_chunks_single_chunk_passthrough(tmp_path: Path):
    audio_dir = tmp_path / "audio"
    single = write_test_wav(audio_dir / "single.wav", duration_sec=0.05, sample_rate=16000)
    called = False

    def spy_concat(*_args):
        nonlocal called
        called = True
        return True

    chunks = [{"audio_url": "/audio/single.wav", "local_path": str(single)}]
    result = await concat_audio_chunks(chunks, audio_dir=audio_dir, concat_fn=spy_concat)
    assert result == "/audio/single.wav"
    assert not called
    assert os.listdir(audio_dir) == ["single.wav"]


@pytest.mark.asyncio
async def test_concat_audio_chunks_multi_chunk_with_inter_chunk_pause(tmp_path: Path):
    sr = 16000
    chunk_a = write_test_wav(tmp_path / "a.wav", duration_sec=0.1, sample_rate=sr, amplitude=4000)
    chunk_b = write_test_wav(tmp_path / "b.wav", duration_sec=0.1, sample_rate=sr, amplitude=4000)
    chunks = [
        {"audio_url": "/audio/a.wav", "local_path": str(chunk_a)},
        {"audio_url": "/audio/b.wav", "local_path": str(chunk_b)},
    ]

    master_url = await concat_audio_chunks(chunks, audio_dir=tmp_path, pause_duration=0.05)
    assert master_url.startswith("/audio/full_") and master_url.endswith(".wav")

    master_name = master_url.rsplit("/", 1)[1]
    assert master_name in os.listdir(tmp_path)
    params, n_frames, samples = _read_wav_frames(tmp_path / master_name)
    assert params == (1, 2, sr)

    expected_chunk_frames = int(sr * 0.1)
    expected_pause_frames = int(sr * 0.05)
    assert n_frames == expected_chunk_frames * 2 + expected_pause_frames
    pause_slice = samples[expected_chunk_frames : expected_chunk_frames + expected_pause_frames]
    assert all(sample == 0 for sample in pause_slice)


@pytest.mark.asyncio
async def test_concat_audio_chunks_missing_and_failing_fallbacks(tmp_path: Path):
    missing_chunks = [
        {"audio_url": "/audio/first.wav", "local_path": str(tmp_path / "missing_0.wav")},
        {"audio_url": "/audio/second.wav", "local_path": str(tmp_path / "missing_1.wav")},
    ]
    assert await concat_audio_chunks(missing_chunks, audio_dir=tmp_path) == "/audio/first.wav"
    assert not any(name.startswith("full_") for name in os.listdir(tmp_path))

    # When one chunk is missing and another is valid, valid audio is still concatenated.
    valid = write_test_wav(tmp_path / "valid.wav", duration_sec=0.05, sample_rate=16000, amplitude=2000)
    partial_chunks = [
        {"audio_url": "/audio/missing.wav", "local_path": str(tmp_path / "gone.wav")},
        {"audio_url": "/audio/valid.wav", "local_path": str(valid)},
    ]
    partial_url = await concat_audio_chunks(partial_chunks, audio_dir=tmp_path)
    assert partial_url.startswith("/audio/full_") and partial_url.endswith(".wav")
    assert partial_url.rsplit("/", 1)[1] in os.listdir(tmp_path)

    # Custom concat_fn returning False or raising falls back to the first chunk URL.
    def failing_concat(*_args):
        raise OSError("disk full")

    assert await concat_audio_chunks(partial_chunks, audio_dir=tmp_path, concat_fn=lambda *_: False) == "/audio/missing.wav"
    assert await concat_audio_chunks(partial_chunks, audio_dir=tmp_path, concat_fn=failing_concat) == "/audio/missing.wav"


@pytest.mark.asyncio
async def test_concat_wav_reexport_and_stream_coordinator_delegation(tmp_path: Path, monkeypatch):
    assert _concat_wav is concat_wav_files

    coord = StreamCoordinator.__new__(StreamCoordinator)
    coord.tts_service = SimpleNamespace(audio_dir=tmp_path)
    coord.concat_wav_fn = None

    recorded: list[tuple[list[str | Path], Path, float]] = []

    def patched_concat(paths, output_path, pause_duration=0.0):
        recorded.append((list(paths), Path(output_path), pause_duration))
        return True

    monkeypatch.setattr(coord, "_concat_wav", patched_concat)
    chunks = [
        {"audio_url": "/audio/0.wav", "local_path": str(tmp_path / "0.wav")},
        {"audio_url": "/audio/1.wav", "local_path": str(tmp_path / "1.wav")},
    ]
    url = await coord._concat_audio_chunks(chunks)
    assert url.startswith("/audio/full_") and url.endswith(".wav")
    assert len(recorded) == 1
    assert recorded[0][0] == [str(tmp_path / "0.wav"), str(tmp_path / "1.wav")]
    assert recorded[0][2] == 0.0
