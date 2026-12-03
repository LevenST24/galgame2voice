import io
import wave
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.utils.audio_spec import (
    _probe_wav_riff_header,
    probe_audio_spec,
    resolve_reference_audio_path,
    validate_reference_audio,
)


def _write_wav(path: Path, duration_seconds: int, sample_rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(b"\x01\x00" * (sample_rate * duration_seconds))


def test_reference_audio_prefers_project_root_over_cwd(tmp_path, monkeypatch):
    dir_a = tmp_path / "project_a"
    dir_b = tmp_path / "workdir_b"

    wav_a = dir_a / "refs" / "x.wav"
    wav_b = dir_b / "refs" / "x.wav"

    _write_wav(wav_a, duration_seconds=5)
    _write_wav(wav_b, duration_seconds=1)

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(dir_a))
    get_settings.cache_clear()
    monkeypatch.chdir(dir_b)

    # Relative path should prefer project root (A) over current working directory (B)
    resolved = resolve_reference_audio_path("refs/x.wav")
    assert resolved == str(wav_a.resolve())

    ok, reason = validate_reference_audio("refs/x.wav")
    assert ok is True
    assert reason == ""

    # Legacy fallback: when only B (workdir) has the file, it should still be found
    wav_only_in_b = dir_b / "refs" / "legacy.wav"
    _write_wav(wav_only_in_b, duration_seconds=5)
    resolved_legacy = resolve_reference_audio_path("refs/legacy.wav")
    assert resolved_legacy == str(wav_only_in_b.resolve())
    ok_legacy, reason_legacy = validate_reference_audio("refs/legacy.wav")
    assert ok_legacy is True
    assert reason_legacy == ""

    # Absolute path should be returned as-is
    abs_path_a = str(wav_a.resolve())
    assert resolve_reference_audio_path(abs_path_a) == abs_path_a

    # Non-existent absolute path should also be returned unchanged
    abs_nonexistent = str((dir_a / "nonexistent.wav").resolve())
    assert resolve_reference_audio_path(abs_nonexistent) == abs_nonexistent


def _streamed_wav(seconds: float, sample_rate: int = 32000) -> bytes:
    """A WAV as ffmpeg writes it to a pipe: RIFF and data sizes left as 0xFFFFFFFF."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(b"\x01\x00" * int(sample_rate * seconds))
    data = bytearray(buf.getvalue())
    data[4:8] = b"\xff\xff\xff\xff"
    pos = data.index(b"data")
    data[pos + 4 : pos + 8] = b"\xff\xff\xff\xff"
    return bytes(data)


async def test_streamed_wav_is_measured_from_the_data_it_holds():
    folder = get_settings().data_dir / "streamed_wav_test"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "streamed_5s.wav"
    path.write_bytes(_streamed_wav(5.0))

    for spec in (probe_audio_spec(str(path)), probe_audio_spec(path.read_bytes()), _probe_wav_riff_header(path.read_bytes())):
        assert spec is not None and abs(spec.duration_s - 5.0) < 0.01, spec

    profile = {
        "name": "测试音色",
        "gpt_weights_path": "weights/test.ckpt",
        "sovits_weights_path": "weights/test.pth",
        "ref_audio_path": str(path),
        "prompt_text": "こんにちは",
    }
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=profile)
    assert created.status_code == 201, created.text
