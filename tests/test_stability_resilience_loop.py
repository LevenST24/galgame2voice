"""Background warmup tasks are kept and drained, and a cancelled conversion leaves no temporary files."""

import asyncio
import io
from pathlib import Path
import tempfile
import wave

import pytest

from galgame2voice.services.voice_manager import VoiceManager
from galgame2voice.utils.audio_converter import convert_wav_to_ogg


async def test_voice_manager_background_task_retention_and_drain(tmp_path):
    vm = VoiceManager(db_path=str(tmp_path / "vm_test.db"))
    completed = False

    async def long_warmup():
        nonlocal completed
        await asyncio.sleep(0.05)
        completed = True

    task = vm._spawn_background(long_warmup())
    assert task in vm._bg_tasks and not task.done()
    await vm.aclose()
    assert completed is True
    assert len(vm._bg_tasks) == 0


async def test_audio_converter_unlinking_under_task_cancellation(monkeypatch):
    wav_io = io.BytesIO()
    with wave.open(wav_io, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 800)

    async def _mock_ffmpeg(*cmd, timeout=30.0):
        Path(cmd[-1]).write_bytes(b"OggS_mock_ogg_content")
        await asyncio.sleep(0.5)

    # Patch discovery too, so the transcode step is reachable without a real ffmpeg install.
    monkeypatch.setattr("galgame2voice.utils.audio_converter.find_ffmpeg", lambda *a, **k: "/fake/ffmpeg")
    monkeypatch.setattr("galgame2voice.utils.audio_converter.run_ffmpeg_command", _mock_ffmpeg)
    conv_task = asyncio.create_task(convert_wav_to_ogg(wav_io.getvalue()))
    await asyncio.sleep(0.02)  # Allow temp files to be created
    conv_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await conv_task
    temp_dir = Path(tempfile.gettempdir())
    assert list(temp_dir.glob("conv_*.ogg")) + list(temp_dir.glob("conv_*.wav")) == []
