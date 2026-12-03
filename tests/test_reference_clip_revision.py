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


@pytest.mark.parametrize("mode", ["synthesize", "stream"])
async def test_overwritten_clip_cached_by_tts_reloads_before_next_line(loaded_voice, mode):
    manager, server, _, reference = loaded_voice
    other_clip = reference.parent / "happy.wav"
    _write_wav(other_clip, 5.0, 100)
    opts = {"ref_audio_path": str(other_clip), "prompt_text": "やった！", "prompt_lang": "ja"}

    async def speak(text):
        if mode == "synthesize":
            return await manager.client.synthesize(text, options=opts)
        return b"".join([chunk async for chunk in manager.client.stream_tts(text, options=opts)])

    # /tts switches GPT-SoVITS's prompt cache to other_clip even when weights stay the same.
    assert await speak("おはよう。")
    assert _refer_calls(server) == ["/tts"]

    _write_wav(other_clip, 6.0, 2000)

    assert await speak("おやすみ。")
    assert _refer_calls(server) == ["/tts", "/set_refer_audio", "/tts"]
    reload_call = next(call for call in server.call_history if call["endpoint"] == "/set_refer_audio")
    assert reload_call["payload"]["refer_audio_path"] == str(other_clip.resolve())

    # Unchanged on the following line: do not resend.
    assert await speak("またね。")
    assert _refer_calls(server) == ["/tts", "/set_refer_audio", "/tts", "/tts"]


async def test_rollback_records_reloaded_reference_revision(loaded_voice):
    manager, server, profile, reference = loaded_voice
    _write_wav(reference, 6.0, 2000)
    bad_profile = {**profile, "id": 8, "name": "坏音色", "ref_audio_path": "invalid_ref.wav"}

    # Step 3 fails on bad_profile and rolls back by sending /set_refer_audio for the active clip.
    assert not await manager.client.switch_voice_profile(bad_profile)
    assert manager.is_active_profile(profile)

    server.call_history.clear()
    assert await manager.client.synthesize("おはよう。")
    assert _refer_calls(server) == ["/tts"]
