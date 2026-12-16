"""The engine sometimes ends a line after its first syllables; such a take is made again, not played and cached."""

import httpx
import pytest

from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.utils.audio_spec import speech_is_cut_off
from tests.helpers.audio import make_test_wav_bytes

LINE = "雨が止むまで、もう少しここで話していかない？"


def _wav(seconds: float) -> bytes:
    return make_test_wav_bytes(duration_sec=seconds, sample_rate=32000, amplitude=4000)


@pytest.fixture
async def client(mock_gpt_sovits, sample_voice_profile):
    client = GptSovitsClient(server=mock_gpt_sovits)
    await client.switch_voice_profile(sample_voice_profile)
    return client


def _engine_takes(monkeypatch, client, *seconds):
    """Makes the engine answer with WAVs of these lengths, in order; returns the texts it was sent."""
    texts = []

    async def request(method, path, json_data=None, **_kwargs):
        texts.append(json_data["text"])
        return httpx.Response(200, content=_wav(seconds[len(texts) - 1]))

    monkeypatch.setattr(client, "_request", request)
    return texts


@pytest.mark.asyncio
@pytest.mark.parametrize("takes,kept", [
    ((0.72, 3.3), 3.3),
    ((0.72, 0.9), 0.9),
    ((0.9, 0.72), 0.9),
    ((3.3,), 3.3),
])
async def test_cut_off_line_is_synthesized_once_more_and_the_longer_take_kept(monkeypatch, client, takes, kept):
    texts = _engine_takes(monkeypatch, client, *takes)
    assert await client.synthesize(LINE) == _wav(kept)
    assert texts == [LINE] * len(takes)


@pytest.mark.asyncio
async def test_fixed_seed_is_not_synthesized_again(monkeypatch, client):
    texts = _engine_takes(monkeypatch, client, 0.72)
    assert await client.synthesize(LINE, options={"seed": 7}) == _wav(0.72)
    assert len(texts) == 1


@pytest.mark.parametrize("text,seconds,speed,pause,cut_off", [
    # Lengths measured on GPT-SoVITS v2ProPlus.
    ("ふーん、そうなんだ。別に興味ないけど。", 1.82, 0.94, 0.28, True),
    (LINE, 0.72, 1.0, 0.28, True),
    ("ふーん、そうなんだ。別に興味ないけど。", 5.02, 0.94, 0.28, False),
    ("昨日のことなら忘れてって言ったでしょ、あれは少し酔ってただけで、本心とかそういうのじゃないから。", 8.0, 0.82, 0.42, False),
    ("……ばか。", 0.84, 1.06, 0.28, False),
    # Nothing to count: the length says nothing about the line.
    ("OK!", 0.4, 1.0, 0.3, False),
])
def test_speech_is_cut_off(text, seconds, speed, pause, cut_off):
    assert speech_is_cut_off(_wav(seconds), text, speed_factor=speed, trailing_pause=pause) is cut_off
