"""Unit tests for audio_artifacts ownership, cancellation cleanup, and discard guards."""

import asyncio
from pathlib import Path
import threading
import time
from unittest.mock import patch

import pytest

from galgame2voice.services.audio_artifacts import (
    discard_new_audio_file,
    discard_repair_audio,
    is_generated_audio_name,
    is_repair_audio_name,
    write_new_audio_file,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("repair_0123456789ab.wav", True),
        ("repair_abcdef012345.wav", True),
        ("repair_0123456789AB.wav", False),  # _REPAIR_AUDIO_NAME is lowercase-only
        ("repair_0123456789a.wav", False),  # 11 hex chars
        ("repair_0123456789abc.wav", False),  # 13 hex chars
        ("repair_0123456789ag.wav", False),  # non-hex char
        ("repair_0123456789ab.wav\n", False),  # trailing newline
        ("../repair_0123456789ab.wav", False),  # path traversal
        ("dir/repair_0123456789ab.wav", False),
        ("full_0123456789ab.wav", False),
        ("chunk_0_0123456789ab.wav", False),
        ("voice_0123456789ab.wav", False),
        ("repair_0123456789ab.mp3", False),
        ("", False),
    ],
)
def test_is_repair_audio_name_boundaries(name: str, expected: bool) -> None:
    assert is_repair_audio_name(name) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("repair_0123456789ab.wav", True),
        ("full_0123456789ab.wav", True),
        ("voice_0123456789ab.wav", True),
        ("chunk_0_0123456789ab.wav", True),
        ("chunk_42_abcdef012345.wav", True),
        ("FULL_0123456789AB.WAV", True),  # GENERATED_AUDIO_NAME uses IGNORECASE
        ("chunk_-1_0123456789ab.wav", False),
        ("chunk__0123456789ab.wav", False),
        ("repair_0123456789ab.wav\n", False),
        ("../full_0123456789ab.wav", False),
        ("user_recording.wav", False),
        ("", False),
    ],
)
def test_is_generated_audio_name_boundaries(name: str, expected: bool) -> None:
    assert is_generated_audio_name(name) is expected


@pytest.mark.asyncio
async def test_write_new_audio_file_exclusive_create_preserves_preexisting(tmp_path: Path) -> None:
    target = tmp_path / "full_0123456789ab.wav"
    target.write_bytes(b"preexisting-audio")

    with pytest.raises(FileExistsError):
        await write_new_audio_file(target, b"new-audio")

    assert target.read_bytes() == b"preexisting-audio"


@pytest.mark.asyncio
async def test_write_new_audio_file_incomplete_write_unlinks_partial(tmp_path: Path) -> None:
    target = tmp_path / "full_0123456789ab.wav"

    class _ShortWriter:
        def __init__(self, real_file):
            self._real = real_file

        def __enter__(self):
            self._real.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._real.__exit__(exc_type, exc, tb)

        def write(self, data: bytes) -> int:
            self._real.write(data[:2])
            return 2

    real_open = Path.open

    def _short_open(self: Path, *args, **kwargs):
        return _ShortWriter(real_open(self, *args, **kwargs))

    with patch.object(Path, "open", _short_open), pytest.raises(OSError, match="Incomplete"):
        await write_new_audio_file(target, b"12345678")

    assert not target.exists()


@pytest.mark.asyncio
async def test_write_new_audio_file_cancelled_mid_write_cleans_up(tmp_path: Path) -> None:
    target = tmp_path / "repair_0123456789ab.wav"
    loop = asyncio.get_running_loop()
    entered_write = asyncio.Event()
    allow_finish = threading.Event()
    thread_done = threading.Event()

    class _SlowWriter:
        def __init__(self, real_file):
            self._real = real_file

        def __enter__(self):
            self._real.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            try:
                return self._real.__exit__(exc_type, exc, tb)
            finally:
                thread_done.set()

        def write(self, data: bytes) -> int:
            loop.call_soon_threadsafe(entered_write.set)
            allow_finish.wait(timeout=5)
            return self._real.write(data)

    real_open = Path.open

    def _slow_open(self: Path, *args, **kwargs):
        return _SlowWriter(real_open(self, *args, **kwargs))

    with patch.object(Path, "open", _slow_open):
        task = asyncio.create_task(write_new_audio_file(target, b"audio-payload"))
        await entered_write.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        allow_finish.set()

    await asyncio.to_thread(thread_done.wait, 5)
    await asyncio.to_thread(time.sleep, 0.02)
    assert not target.exists()


@pytest.mark.asyncio
async def test_write_new_audio_file_cancelled_post_close_cleans_up(tmp_path: Path) -> None:
    target = tmp_path / "repair_abcdef012345.wav"

    async def _run_and_maybe_cancel(fn, *args, **kwargs):
        result = fn(*args, **kwargs)
        if fn.__name__ == "write":
            raise asyncio.CancelledError
        return result

    with patch(
        "galgame2voice.services.audio_artifacts.asyncio.to_thread",
        side_effect=_run_and_maybe_cancel,
    ), pytest.raises(asyncio.CancelledError):
        await write_new_audio_file(target, b"post-close-payload")

    assert not target.exists()


@pytest.mark.asyncio
async def test_discard_repair_audio_rejects_outside_non_repair_and_symlink(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    other_dir = tmp_path / "other"
    audio_dir.mkdir()
    other_dir.mkdir()

    outside = other_dir / "repair_0123456789ab.wav"
    outside.write_bytes(b"outside")
    non_repair = audio_dir / "full_0123456789ab.wav"
    non_repair.write_bytes(b"non-repair")
    owned_repair = audio_dir / "repair_0123456789ab.wav"
    owned_repair.write_bytes(b"owned-repair")

    await discard_repair_audio(audio_dir, outside)
    await discard_repair_audio(audio_dir, non_repair)
    assert outside.exists()
    assert non_repair.exists()

    symlink_repair = audio_dir / "repair_abcdef012345.wav"
    with patch.object(Path, "is_symlink", return_value=True):
        await discard_repair_audio(audio_dir, owned_repair)
    assert owned_repair.exists()
    assert not symlink_repair.exists()

    await discard_repair_audio(audio_dir, owned_repair)
    assert not owned_repair.exists()


@pytest.mark.asyncio
async def test_discard_new_audio_file_unlinks_and_ignores_missing(tmp_path: Path) -> None:
    target = tmp_path / "voice_0123456789ab.wav"
    target.write_bytes(b"voice")

    await discard_new_audio_file(target)
    assert not target.exists()

    # Idempotent when already missing.
    await discard_new_audio_file(target)
    assert not target.exists()
