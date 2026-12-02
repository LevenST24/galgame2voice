"""A reference clip saved over the same file reaches the engine again.

GPT-SoVITS keeps the prompt built from the reference clip keyed by its path
string: /tts only re-reads the file when the path differs from the cached one,
while /set_refer_audio always re-reads it. So a clip trimmed and saved over the
same file must be sent with /set_refer_audio again.
"""
import wave

import pytest

from galgame2voice.config import get_settings
from galgame2voice.services.voice_manager import VoiceManager
from tests.conftest import MockGptSovitsServer


def _write_wav(path, seconds, amplitude):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(32000)
        audio.writeframes(amplitude.to_bytes(2, "little", signed=True) * int(32000 * seconds))


def _refer_calls(server):
    return [call["endpoint"] for call in server.call_history if call["endpoint"] in ("/set_refer_audio", "/tts")]


@pytest.fixture
async def loaded_voice():
    folder = get_settings().data_dir / "refs"
    folder.mkdir(parents=True, exist_ok=True)
    reference = folder / "我的声音.wav"
    _write_wav(reference, 5.0, 100)
    server = MockGptSovitsServer()
    manager = VoiceManager(server)
    profile = {"id": 7, "name": "自定义", "gpt_weights_path": "weights/a.ckpt",
               "sovits_weights_path": "weights/a.pth", "ref_audio_path": str(reference),
               "prompt_text": "こんにちは", "prompt_lang": "ja", "text_lang": "ja"}
    assert await manager.client.switch_voice_profile(profile)
    assert _refer_calls(server) == ["/set_refer_audio"]
    server.call_history.clear()
    return manager, server, profile, reference


async def test_overwritten_clip_makes_voice_switch_resend_it(loaded_voice):
    manager, server, profile, reference = loaded_voice
    assert manager.is_active_profile(profile)

    # The player trims the clip and saves it over the same file.
    _write_wav(reference, 6.0, 2000)

    assert not manager.is_active_profile(profile)
    assert await manager.client.switch_voice_profile(profile)
    assert _refer_calls(server) == ["/set_refer_audio"]
    assert manager.is_active_profile(profile)


async def test_line_after_overwrite_reloads_clip_before_synthesis(loaded_voice):
    manager, server, _, reference = loaded_voice
    _write_wav(reference, 6.0, 2000)

    assert await manager.client.synthesize("おはよう。")
    assert _refer_calls(server) == ["/set_refer_audio", "/tts"]

    assert await manager.client.synthesize("おやすみ。")
    assert _refer_calls(server) == ["/set_refer_audio", "/tts", "/tts"]


async def test_unchanged_clip_is_not_resent(loaded_voice):
    manager, server, profile, _ = loaded_voice
    assert await manager.client.synthesize("おはよう。")
    assert manager.is_active_profile(profile)
    assert await manager.client.switch_voice_profile(profile)
    assert _refer_calls(server) == ["/tts"]
