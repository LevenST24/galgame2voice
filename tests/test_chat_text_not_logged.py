"""Players are told they can attach logs/ when asking for help, so voice failures
must not write the chat line itself into the log."""

import logging
from types import SimpleNamespace

import httpx

from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.gpt_sovits_client import ENDPOINT_TTS, GptSovitsClient

SECRET_LINE = "今夜は先輩とずっと一緒にいたいです"


def _leaked(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if SECRET_LINE[:8] in r.getMessage()]


async def test_failed_voice_chunk_logs_length_not_text(caplog):
    async def synthesize_to_file(*_a, **_k):
        raise httpx.ConnectError("All connection attempts failed")

    tts = SimpleNamespace(
        synthesize_to_file=synthesize_to_file,
        client=SimpleNamespace(base_url="http://127.0.0.1:9880"),
    )
    caplog.set_level(logging.INFO)
    data, err = await TtsStreamPipeline(tts, "gen1").synthesize_chunk(SECRET_LINE, 3, {})

    assert data is None and err
    assert not _leaked(caplog)
    assert any(f"chunk 3 ({len(SECRET_LINE)} chars)" in r.getMessage() for r in caplog.records)


async def test_transient_retry_does_not_log_text(caplog, mock_gpt_sovits, sample_voice_profile):
    client = GptSovitsClient(server=mock_gpt_sovits)
    await client.switch_voice_profile(sample_voice_profile)
    real_request = client._request
    failed = []

    async def flaky_request(method, path, *args, **kwargs):
        if path == ENDPOINT_TTS and not failed:
            failed.append(path)
            raise httpx.ConnectError("All connection attempts failed")
        return await real_request(method, path, *args, **kwargs)

    client._request = flaky_request
    caplog.set_level(logging.INFO)
    audio = await client.synthesize(SECRET_LINE)

    assert audio.startswith(b"RIFF") and failed
    assert any("retrying" in r.getMessage() for r in caplog.records)
    assert not _leaked(caplog)
