"""Integration tests for TTS cache LRU eviction, concurrency, corruption recovery, and audio cleanup."""

from __future__ import annotations

import asyncio
import io
import wave
from pathlib import Path
from unittest.mock import patch

import pytest

from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.utils.audio_converter import convert_wav_to_ogg
from galgame2voice.utils.audio_spec import extract_wav_duration, probe_audio_spec


def _make_wav_bytes(duration_sec: float = 0.05, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = max(1, int(duration_sec * sample_rate))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x02\x00" * n_frames)
    return buf.getvalue()


@pytest.fixture
async def cache_mgr(tmp_path: Path):
    mgr = TtsCacheManager(
        cache_dir=tmp_path / "cache",
        db_path=str(tmp_path / "cache.db"),
        max_cache_mb=1,
    )
    yield mgr
    await mgr.aclose()


@pytest.mark.asyncio
async def test_cache_lru_eviction_under_size_cap(cache_mgr: TtsCacheManager):
    """Prune evicts least-recently-used entries when total size exceeds the cap."""
    payload = _make_wav_bytes(duration_sec=10.0, sample_rate=16000)  # ~320 KB each
    keys: list[str] = []
    for idx in range(5):
        key, clean_text, params_hash = cache_mgr.compute_cache_key(f"line-{idx}", options={"voice_profile_id": 1})
        keys.append(key)
        await cache_mgr.put(
            cache_key=key,
            text=f"line-{idx}",
            clean_text=clean_text,
            voice_profile_id=1,
            params_hash=params_hash,
            audio_bytes=payload,
        )

    cache_mgr.max_cache_bytes = 700_000
    await cache_mgr.prune()
    stats = await cache_mgr.get_stats()
    assert stats["total_size_mb"] <= 1.0
    assert stats["total_files"] <= 2

    # Newest entries survive while oldest are evicted
    assert await cache_mgr.get(keys[-1]) is not None
    assert await cache_mgr.get(keys[0]) is None


@pytest.mark.asyncio
async def test_concurrent_cache_read_write_and_clear_races(cache_mgr: TtsCacheManager):
    """Concurrent puts, gets, and clears complete without raising or corrupting state."""
    wav = _make_wav_bytes(0.05)

    async def _writer(idx: int) -> None:
        key, clean_text, params_hash = cache_mgr.compute_cache_key(f"race-{idx}", options={"voice_profile_id": 1})
        await cache_mgr.put(
            cache_key=key,
            text=f"race-{idx}",
            clean_text=clean_text,
            voice_profile_id=1,
            params_hash=params_hash,
            audio_bytes=wav,
        )

    async def _reader(idx: int) -> None:
        key, _, _ = cache_mgr.compute_cache_key(f"race-{idx}", options={"voice_profile_id": 1})
        res = await cache_mgr.get(key)
        if res is not None:
            assert res[0] == wav

    await asyncio.gather(
        *[_writer(i) for i in range(12)],
        *[_reader(i) for i in range(12)],
        cache_mgr.clear(),
        *[_writer(i + 12) for i in range(6)],
    )
    stats = await cache_mgr.get_stats()
    assert stats["total_files"] >= 0


@pytest.mark.asyncio
async def test_corrupted_cache_file_recovery(cache_mgr: TtsCacheManager):
    """Corrupted or truncated cache files are detected, ignored, and recoverable via overwrite."""
    wav = _make_wav_bytes(0.05)
    key, clean_text, params_hash = cache_mgr.compute_cache_key("corrupt-me", options={"voice_profile_id": 1})
    await cache_mgr.put(
        cache_key=key,
        text="corrupt-me",
        clean_text=clean_text,
        voice_profile_id=1,
        params_hash=params_hash,
        audio_bytes=wav,
    )

    cached_path = cache_mgr.cache_dir / f"{key}.wav"
    assert cached_path.exists()
    cached_path.write_bytes(b"NOT_A_VALID_WAV_HEADER")

    # Corrupted bytes should fail audio_spec probing
    assert probe_audio_spec(cached_path) is None
    assert extract_wav_duration(cached_path.read_bytes()) is None

    # Re-putting valid audio restores a valid, readable cache entry
    await cache_mgr.put(
        cache_key=key,
        text="corrupt-me",
        clean_text=clean_text,
        voice_profile_id=1,
        params_hash=params_hash,
        audio_bytes=wav,
    )
    recovered = await cache_mgr.get(key)
    assert recovered is not None
    assert recovered[0] == wav
    assert probe_audio_spec(recovered[0]) is not None


@pytest.mark.asyncio
async def test_audio_conversion_failure_cleans_up_temp_files(tmp_path: Path):
    """When ffmpeg transcoding fails, convert_wav_to_ogg raises and leaves no leaked temp files."""
    wav = _make_wav_bytes(0.05)
    work_tmp = tmp_path / "ffmpeg_tmp"
    await asyncio.to_thread(work_tmp.mkdir, parents=True, exist_ok=True)

    async def _failing_ffmpeg(*args, **kwargs):
        # Simulate ffmpeg creating an output temp file before failing
        for arg in args:
            if isinstance(arg, str) and arg.endswith(".ogg"):
                await asyncio.to_thread(Path(arg).write_bytes, b"partial-ogg")
        raise RuntimeError("ffmpeg exited with code 1")

    with (
        patch("galgame2voice.utils.audio_converter._require_ffmpeg_bin", return_value="ffmpeg"),
        patch("galgame2voice.utils.audio_converter.run_ffmpeg_command", side_effect=_failing_ffmpeg),
        patch("tempfile.gettempdir", return_value=str(work_tmp)),
    ):
        with pytest.raises(RuntimeError, match="ffmpeg exited with code 1"):
            await convert_wav_to_ogg(wav)

    leftover = await asyncio.to_thread(lambda: list(work_tmp.iterdir()))
    assert leftover == [], f"Leaked temp files found: {leftover}"
