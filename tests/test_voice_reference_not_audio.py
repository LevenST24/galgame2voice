"""A video or m4a renamed to .wav is refused when saving a voice, with a message that says so."""

import wave

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app

_FAKE_WAV_DETAIL = (
    "这个文件不是真正的 .wav 音频（可能是改了扩展名的视频或其他格式），请先转换成 wav/ogg/mp3/flac 再选择。"
)


def _folder():
    folder = get_settings().data_dir / "ref_not_audio_test"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _profile(ref_audio_path: str) -> dict:
    return {
        "name": "测试音色",
        "gpt_weights_path": "weights/test.ckpt",
        "sovits_weights_path": "weights/test.pth",
        "ref_audio_path": ref_audio_path,
        "prompt_text": "こんにちは",
    }


async def test_video_renamed_to_wav_is_refused_when_saving():
    fake = _folder() / "video.wav"
    fake.write_bytes(b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 4096)
    good = _folder() / "ok.wav"
    with wave.open(str(good), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x01\x00" * 16000 * 5)
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=_profile(str(fake)))
        assert created.status_code == 422, created.text
        assert created.json()["detail"] == _FAKE_WAV_DETAIL

        created = await client.post("/api/voice/profiles", json=_profile(str(good)))
        assert created.status_code == 201, created.text
        updated = await client.put(f"/api/voice/profiles/{created.json()['id']}", json={"ref_audio_path": str(fake)})
        assert updated.status_code == 422, updated.text
        assert updated.json()["detail"] == _FAKE_WAV_DETAIL


@pytest.mark.parametrize(("name", "head"), [
    ("frames.mp3", b"\xff\xfb\x90\x64" + b"\x00" * 64),
    ("tagged.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 64),
    ("lossless.flac", b"fLaC\x00\x00\x00\x22" + b"\x00" * 64),
    ("vorbis.ogg", b"OggS\x00\x02" + b"\x00" * 64),
    ("mp3_named.wav", b"\xff\xfb\x90\x64" + b"\x00" * 64),
])
async def test_real_audio_whose_length_is_unknown_is_still_saved(name, head):
    (_folder() / name).write_bytes(head)
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=_profile(str(_folder() / name)))
    assert created.status_code == 201, created.text
