"""Saving a custom voice with reference audio outside GPT-SoVITS's 3~10 s range is refused up front."""

import wave
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.utils.audio_spec import probe_audio_spec

# MPEG-1 Layer III, 44.1 kHz, 128 kbps, mono: 417-byte frames of 1152 samples (418 with padding).
_MP3_HEADER = b"\xff\xfb\x90\xc0"
_MP3_PADDED_HEADER = b"\xff\xfb\x92\xc0"
_MP3_FRAME_SECONDS = 1152 / 44100


def _mp3_frame(header: bytes = _MP3_HEADER) -> bytes:
    return header + b"\x00" * ((418 if header == _MP3_PADDED_HEADER else 417) - 4)


def _xing_frame(frames: int, lame_delay_padding: tuple[int, int] | None = None) -> bytes:
    """Info frame as LAME writes it: "Xing" after the mono side info, then the LAME tag."""
    body = bytearray(_mp3_frame())
    tag = b"Xing" + (1).to_bytes(4, "big") + frames.to_bytes(4, "big")
    if lame_delay_padding is not None:
        delay, padding = lame_delay_padding
        tag += b"LAME3.100" + b"\x00" * 12 + ((delay << 12) | padding).to_bytes(3, "big")
    body[21 : 21 + len(tag)] = tag
    return bytes(body)


def _mp3_bytes(frames: int) -> bytes:
    return b"".join(_mp3_frame(_MP3_PADDED_HEADER if i % 3 == 2 else _MP3_HEADER) for i in range(frames))


def _flac_bytes(seconds: float, rate: int = 48000, channels: int = 2) -> bytes:
    total = round(seconds * rate)
    packed = (rate << 44) | ((channels - 1) << 41) | (15 << 36) | total
    streaminfo = (4096).to_bytes(2, "big") * 2 + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16
    return b"fLaC" + b"\x80" + len(streaminfo).to_bytes(3, "big") + streaminfo


def _write_clip(name: str, seconds: float) -> tuple[str, float]:
    """Writes a wav/mp3/flac clip of about `seconds` and returns (path, its exact length)."""
    if name.endswith(".wav"):
        return _write_wav(name, seconds), seconds
    folder = get_settings().data_dir / "ref_length_test"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    if name.endswith(".flac"):
        path.write_bytes(_flac_bytes(seconds))
        return str(path), round(seconds * 48000) / 48000
    frames = round(seconds / _MP3_FRAME_SECONDS)
    path.write_bytes(_mp3_bytes(frames))
    return str(path), frames * _MP3_FRAME_SECONDS


def _write_wav(name: str, seconds: float) -> str:
    folder = get_settings().data_dir / "ref_length_test"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    rate = 16000
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(b"\x01\x00" * int(rate * seconds))
    return str(path)


def _profile(ref_audio_path: str) -> dict:
    return {
        "name": "测试音色",
        "gpt_weights_path": "weights/test.ckpt",
        "sovits_weights_path": "weights/test.pth",
        "ref_audio_path": ref_audio_path,
        "prompt_text": "こんにちは",
    }


@pytest.mark.parametrize(("seconds", "shown"), [(12.0, "12.0"), (1.5, "1.5")])
async def test_out_of_range_reference_audio_is_refused_with_its_length(seconds, shown):
    long_ref = _write_wav(f"ref_{seconds}.wav", seconds)
    good_ref = _write_wav("ok.wav", 5.0)
    expected = f"参考音频长 {shown} 秒，GPT-SoVITS 只接受 3～10 秒的参考音频，请换一段。"
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=_profile(long_ref))
        assert created.status_code == 422, created.text
        assert created.json()["detail"] == expected

        created = await client.post("/api/voice/profiles", json=_profile(good_ref))
        assert created.status_code == 201, created.text
        profile_id = created.json()["id"]

        updated = await client.put(f"/api/voice/profiles/{profile_id}", json={"ref_audio_path": long_ref})
        assert updated.status_code == 422, updated.text
        assert updated.json()["detail"] == expected
    async with get_db() as conn:
        stored = await crud.get_voice_profile(conn, profile_id)
    assert stored is not None and stored.ref_audio_path.endswith("ok.wav")


async def test_reference_audio_that_cannot_be_measured_is_left_to_the_engine():
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=_profile("audio/not_there_yet.wav"))
        assert created.status_code == 201, created.text


@pytest.mark.parametrize("ext", ["wav", "mp3", "flac"])
@pytest.mark.parametrize("seconds", [15.0, 1.5])
async def test_out_of_range_reference_audio_is_refused_for_every_listed_format(ext, seconds):
    ref, exact = _write_clip(f"录音_{seconds}.{ext}", seconds)
    expected = f"参考音频长 {exact:.1f} 秒，GPT-SoVITS 只接受 3～10 秒的参考音频，请换一段。"
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=_profile(ref))
    assert created.status_code == 422, created.text
    assert created.json()["detail"] == expected


@pytest.mark.parametrize("ext", ["mp3", "flac"])
async def test_in_range_mp3_and_flac_reference_audio_is_accepted(ext):
    ref, _ = _write_clip(f"ok.{ext}", 5.0)
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=_profile(ref))
    assert created.status_code == 201, created.text


async def test_mp3_measured_a_little_over_ten_seconds_is_left_to_the_engine():
    # Without a gapless header the frames include the encoder's delay and padding, so a
    # clip cut at 10 s can measure ~10.1 s here while the engine trims it back under 10 s.
    folder = get_settings().data_dir / "ref_length_test"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "edge.mp3"
    path.write_bytes(_mp3_bytes(386))  # 10.08 s
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=_profile(str(path)))
    assert created.status_code == 201, created.text


def _probe(tmp_path: Path, name: str, data: bytes):
    path = tmp_path / name
    path.write_bytes(data)
    return probe_audio_spec(path)


def test_flac_length_is_read_from_streaminfo(tmp_path):
    spec = _probe(tmp_path, "a.flac", _flac_bytes(7.25, rate=44100, channels=1))
    assert spec is not None
    assert spec.duration_s == pytest.approx(7.25, abs=1e-4)
    assert (spec.sample_rate, spec.channels) == (44100, 1)


def test_flac_with_unknown_sample_count_is_not_measured(tmp_path):
    assert _probe(tmp_path, "a.flac", _flac_bytes(0)) is None


def test_mp3_length_is_summed_over_frames_after_id3_tags(tmp_path):
    id3v2 = b"ID3\x04\x00\x00\x00\x00\x01\x00" + b"\x00" * 128  # 128-byte tag, size is syncsafe
    id3v1 = b"TAG" + b"\x00" * 125
    spec = _probe(tmp_path, "a.mp3", id3v2 + _mp3_bytes(200) + id3v1)
    assert spec is not None
    assert spec.duration_s == pytest.approx(200 * _MP3_FRAME_SECONDS, abs=1e-6)
    assert (spec.sample_rate, spec.channels) == (44100, 1)

    cut_short = _probe(tmp_path, "b.mp3", _mp3_bytes(200)[:-100])
    assert cut_short is not None
    assert cut_short.duration_s == pytest.approx(199 * _MP3_FRAME_SECONDS, abs=1e-6)


def test_mp3_length_comes_from_the_xing_frame_count_minus_encoder_delay(tmp_path):
    data = _xing_frame(300, lame_delay_padding=(576, 1000)) + _mp3_bytes(300)
    spec = _probe(tmp_path, "a.mp3", data)
    assert spec is not None
    assert spec.duration_s == pytest.approx((300 * 1152 - 576 - 1000) / 44100, abs=1e-6)

    no_lame = _probe(tmp_path, "b.mp3", _xing_frame(300) + _mp3_bytes(300))
    assert no_lame is not None
    assert no_lame.duration_s == pytest.approx(300 * _MP3_FRAME_SECONDS, abs=1e-6)


def test_mp3_that_is_not_mpeg_audio_is_not_measured(tmp_path):
    assert _probe(tmp_path, "a.mp3", b"\x00\x01junk" * 1000) is None
    assert _probe(tmp_path, "b.mp3", _mp3_bytes(50) + b"not a frame or a tag" * 50) is None
