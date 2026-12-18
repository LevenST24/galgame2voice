"""Voice engine not running: the line fails at once so its text shows, instead of asking the engine twice."""

import httpx
import pytest

from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from tests.helpers.audio import make_test_wav_bytes

LINE = "雨が止むまで、もう少しここで話していかない？"


@pytest.fixture
async def client(mock_gpt_sovits, sample_voice_profile):
    client = GptSovitsClient(server=mock_gpt_sovits)
    await client.switch_voice_profile(sample_voice_profile)
    return client


def _refused(url):
    """The chain httpx raises when nothing listens: ConnectError caused by ConnectionRefusedError."""
    request = httpx.Request("POST", url)
    try:
        try:
            raise ConnectionRefusedError(10061, "No connection could be made because the target machine actively refused it")
        except ConnectionRefusedError as refused:
            raise httpx.ConnectError("All connection attempts failed", request=request) from refused
    except httpx.ConnectError as exc:
        return exc


def _engine(monkeypatch, client, *answers):
    """The engine raises or returns these, in order; returns the paths it was asked for."""
    paths = []

    async def request(method, path, json_data=None, **_kwargs):
        paths.append(path)
        answer = answers[len(paths) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(client, "_request", request)
    return paths


@pytest.mark.asyncio
async def test_engine_that_refuses_the_connection_is_asked_once(monkeypatch, client):
    refused = _refused(f"{client.base_url}/tts")
    paths = _engine(monkeypatch, client, refused, refused)

    with pytest.raises(httpx.ConnectError):
        await client.synthesize(LINE)

    assert paths == ["/tts"]


@pytest.mark.asyncio
async def test_engine_that_dropped_the_connection_is_asked_again(monkeypatch, client):
    wav = make_test_wav_bytes(duration_sec=3.3, sample_rate=32000, amplitude=4000)
    paths = _engine(monkeypatch, client, httpx.RemoteProtocolError("Server disconnected"), httpx.Response(200, content=wav))

    assert await client.synthesize(LINE) == wav
    assert paths == ["/tts", "/tts"]
