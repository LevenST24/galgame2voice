import asyncio
import functools
import io
import logging
import math
import struct
import sys
import wave
from pathlib import Path

import httpx
import pytest

from galgame2voice.services import gpt_sovits_client as gsc_mod
from galgame2voice.services.gpt_sovits_client import (
    SWITCH_TIMEOUT,
    TTS_PRESETS,
    TTS_TIMEOUT,
    GptSovitsClient,
    async_probe_audio_duration_seconds,
    probe_audio_duration_seconds,
    resolve_tts_options,
    validate_reference_audio,
)
from galgame2voice.utils.audio_spec import _probe_wav_riff_header, probe_audio_spec


def _make_test_wav(file_path: Path, duration_sec: float = 4.0, sample_rate: int = 16000) -> Path:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(
            struct.pack("<h", 4000 if (i // 100) % 2 == 0 else -4000) for i in range(int(sample_rate * duration_sec))
        ))
    file_path.write_bytes(buf.getvalue())
    return file_path


def test_probe_audio_duration_seconds_none_or_missing(tmp_path):
    assert probe_audio_duration_seconds(None) is None
    assert probe_audio_duration_seconds("") is None
    assert probe_audio_duration_seconds(str(tmp_path / "non_existent_audio.wav")) is None


@pytest.mark.asyncio
async def test_async_probe_audio_duration_seconds(tmp_path):
    wav_path = _make_test_wav(tmp_path / "async_probe.wav", duration_sec=5.0)
    dur = await async_probe_audio_duration_seconds(wav_path)
    assert dur is not None and abs(dur - 5.0) < 0.1
    assert await async_probe_audio_duration_seconds(wav_path) == dur
    for missing in (None, "", tmp_path / "does_not_exist.wav"):
        assert await async_probe_audio_duration_seconds(missing) is None


@pytest.mark.parametrize("as_bytes", [False, True])
def test_validate_reference_audio_duration_window(tmp_path, as_bytes):
    for seconds, ok in ((2.0, False), (5.0, True), (12.0, False)):
        wav = _make_test_wav(tmp_path / f"{seconds}.wav", duration_sec=seconds)
        result = validate_reference_audio(wav.read_bytes() if as_bytes else str(wav))
        if ok:
            assert result == (True, "")
        else:
            assert result[0] is False
            assert "outside the 3~10s range" in result[1]
    if as_bytes:
        ok_empty, msg_empty = validate_reference_audio(b"")
        assert ok_empty is False and "empty reference audio data" in msg_empty
        # Undecodable bytes are left for the engine to decide.
        assert validate_reference_audio(b"EXOTIC_AUDIO_FORMAT_DATA_STREAM") == (True, "")
    else:
        ok_missing, msg_missing = validate_reference_audio(str(tmp_path / "ghost.wav"))
        assert ok_missing is False and "not found" in msg_missing


def test_probe_audio_spec_bytes_and_raw_riff_fallback(tmp_path, monkeypatch):
    data = _make_test_wav(tmp_path / "riff_test.wav", duration_sec=4.0).read_bytes()
    for spec in (probe_audio_spec(data), _probe_wav_riff_header(data)):
        assert abs(spec.duration_s - 4.0) < 0.1
        assert (spec.sample_rate, spec.channels) == (16000, 1)

    monkeypatch.setitem(sys.modules, "soundfile", None)
    monkeypatch.setitem(sys.modules, "wave", None)
    fallback_spec = probe_audio_spec(data)
    assert abs(fallback_spec.duration_s - 4.0) < 0.1
    assert fallback_spec.sample_rate == 16000


@pytest.fixture
async def switched_client(mock_gpt_sovits, sample_voice_profile):
    client = GptSovitsClient(server=mock_gpt_sovits)
    await client.switch_voice_profile(sample_voice_profile)
    return client


@pytest.mark.asyncio
async def test_synthesize_empty_after_cleaning_raises_value_error(mock_gpt_sovits, switched_client):
    calls_before = len(mock_gpt_sovits.call_history)
    with pytest.raises(ValueError, match="empty after cleaning"):
        await switched_client.synthesize("（笑）（ため息）（静寂）")
    assert len(mock_gpt_sovits.call_history) == calls_before
    assert not any(call["endpoint"] == "/tts" for call in mock_gpt_sovits.call_history)


@pytest.mark.parametrize(
    "options,payload_key,expected",
    [({"cut_option": f"cut{i}"}, "text_split_method", f"cut{i}") for i in range(6)]
    + [({"text_language": lang}, "text_lang", lang) for lang in ("ja", "zh", "en")],
)
@pytest.mark.asyncio
async def test_synthesize_options_map_to_payload(mock_gpt_sovits, switched_client, options, payload_key, expected):
    text = "テスト" if "cut_option" in options else "Hello/你好/こんにちは"
    assert (await switched_client.synthesize(text, options=options)).startswith(b"RIFF")
    assert mock_gpt_sovits.call_history[-1]["endpoint"] == "/tts"
    assert mock_gpt_sovits.call_history[-1]["payload"][payload_key] == expected


@pytest.mark.parametrize(
    "options,expected",
    [
        ({"preset": "high_quality"}, {"top_k": 20, "temperature": 0.8, "text_split_method": "cut5"}),
        ({"preset": "low_latency"}, {"top_k": 5, "temperature": 0.5, "speed": 1.2, "text_split_method": "cut5"}),
        (
            {"preset": "balanced", "speed": 1.5, "top_k": 30, "text_split_method": "cut3"},
            {"speed": 1.5, "top_k": 30, "text_split_method": "cut3"},
        ),
        ({"preset": "high_quality", "speed": 0.1}, {"speed": 0.1, "top_k": 20}),
        ({"preset": "low_latency", "speed": 3.0}, {"speed": 3.0, "top_k": 5}),
        ({"temperature": 0.0}, {"temperature": 0.0}),
        ({"temperature": 2.0}, {"temperature": 2.0}),
        ({"top_k": 1}, {"top_k": 1}),
        ({"top_k": 100}, {"top_k": 100}),
        ({"top_p": 0.01}, {"top_p": 0.01}),
        ({"top_p": 1.0}, {"top_p": 1.0}),
        (
            {"preset": "non_existent_preset_xyz"},
            {k: TTS_PRESETS["balanced"][k] for k in ("speed", "top_k", "temperature")},
        ),
    ],
)
def test_resolve_tts_options_presets_and_overrides(options, expected):
    resolved = resolve_tts_options(options)
    assert {k: resolved[k] for k in expected} == expected


@pytest.mark.asyncio
async def test_client_endpoints_and_health(mock_gpt_sovits):
    client = GptSovitsClient(server=mock_gpt_sovits)
    health = await client.check_health()
    assert health["connected"] is True
    assert health["status"] == "running"
    assert (await client.control("restart"))["status"] == "running"


@pytest.mark.asyncio
async def test_set_individual_weights(mock_gpt_sovits):
    client = GptSovitsClient(server=mock_gpt_sovits)
    assert await client.set_gpt_weights("weights/custom.ckpt") is True
    assert mock_gpt_sovits.current_gpt_weights == "weights/custom.ckpt"
    assert await client.set_sovits_weights("weights/custom.pth") is True
    assert mock_gpt_sovits.current_sovits_weights == "weights/custom.pth"
    assert await client.set_refer_audio("ref/custom.wav", "カスタムテキスト", "ja") is True
    assert mock_gpt_sovits.current_refer_audio == "ref/custom.wav"


def _make_profile(label: str, suffix: str) -> dict[str, str]:
    return {
        "name": f"Profile{label}",
        "gpt_weights_path": f"weights/{suffix}.ckpt",
        "sovits_weights_path": f"weights/{suffix}.pth",
        "refer_audio_path": f"ref/{suffix}.wav",
        "refer_text": f"テキスト{label}",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_step", ["set_sovits_weights", "set_refer_audio"])
async def test_switch_rolls_back_to_previous_profile_on_failure(mock_gpt_sovits, failing_step):
    client = GptSovitsClient(server=mock_gpt_sovits)
    await client.switch_voice_profile(_make_profile("A", "a"))
    assert mock_gpt_sovits.current_gpt_weights == "weights/a.ckpt"
    mock_gpt_sovits.fail_on_step(failing_step)
    assert await client.switch_voice_profile(_make_profile("B", "b")) is False
    assert mock_gpt_sovits.current_gpt_weights == "weights/a.ckpt"
    if failing_step == "set_refer_audio":
        assert mock_gpt_sovits.current_sovits_weights == "weights/a.pth"


@pytest.mark.asyncio
async def test_synthesize_and_streaming(switched_client):
    audio_bytes = await switched_client.synthesize("（笑顔で）こんにちは、先生！")
    assert audio_bytes.startswith(b"RIFF")
    assert len(audio_bytes) > 44
    chunks = [chunk async for chunk in switched_client.stream_tts("（優しく）今日もお疲れ様でした。", chunk_size=512)]
    assert b"".join(chunks).startswith(b"RIFF")
    assert len(chunks) > 1


@pytest.mark.asyncio
async def test_inference_mutex_serialization(mock_gpt_sovits):
    client = GptSovitsClient(server=mock_gpt_sovits)
    mock_gpt_sovits.simulate_latency_s = 0.05
    profiles = [
        {"name": f"P{i}", "gpt_weights_path": f"w{i}.ckpt", "sovits_weights_path": f"w{i}.pth",
         "refer_audio_path": f"r{i}.wav", "refer_text": f"t{i}"}
        for i in (1, 2)
    ]
    assert await asyncio.gather(*(client.switch_voice_profile(p) for p in profiles)) == [True, True]
    assert mock_gpt_sovits.max_concurrent_seen == 1


MOCK_WAV = (
    b"RIFF\x24\x08\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    b"\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x08\x00\x00"
    + (b"\x00\x7f" * 1024)
)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_mode", ["synthesize", "stream"])
async def test_old_client_drains_promptly_while_new_client_busy(caplog, new_mode):
    caplog.set_level(logging.WARNING)
    old_started, old_release = asyncio.Event(), asyncio.Event()

    async def old_handler(request: httpx.Request) -> httpx.Response:
        old_started.set()
        await old_release.wait()
        return httpx.Response(200, content=MOCK_WAV, headers={"Content-Type": "audio/wav"})

    old_client = httpx.AsyncClient(transport=httpx.MockTransport(old_handler))
    client = GptSovitsClient(base_url="http://engine-old.test:9880", client=old_client)
    client._model_state_uncertain = False
    client.current_refer_audio = "dummy.wav"
    old_task = asyncio.create_task(client.synthesize("旧客户端消息", options={"ref_audio_path": "dummy.wav"}))
    await asyncio.wait_for(old_started.wait(), timeout=2.0)
    await client.set_base_url("http://engine-new.test:9880")
    if new_mode == "synthesize":
        assert client._client is None

    new_started, new_release = asyncio.Event(), asyncio.Event()

    async def new_handler(request: httpx.Request) -> httpx.Response:
        new_started.set()
        await new_release.wait()
        return httpx.Response(200, content=MOCK_WAV, headers={"Content-Type": "audio/wav"})

    async def stream_generator():
        new_started.set()
        yield MOCK_WAV[:512]
        await new_release.wait()
        yield MOCK_WAV[512:]

    async def streaming_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream_generator(), headers={"Content-Type": "audio/wav"})

    new_client = httpx.AsyncClient(
        transport=httpx.MockTransport(new_handler if new_mode == "synthesize" else streaming_handler)
    )
    client._client = new_client
    client._model_state_uncertain = False
    client.current_refer_audio = "dummy.wav"
    old_release.set()
    await asyncio.wait_for(old_task, timeout=2.0)

    async def consume_stream():
        return [c async for c in client.stream_tts("ストリーミングテスト", options={"ref_audio_path": "dummy.wav"})]

    new_task = asyncio.create_task(
        client.synthesize("新客户端消息", options={"ref_audio_path": "dummy.wav"})
        if new_mode == "synthesize" else consume_stream()
    )
    await asyncio.wait_for(new_started.wait(), timeout=2.0)
    try:
        # The old pool has no in-flight requests left, so it must close without the grace period.
        await asyncio.sleep(0.6)
        assert old_client.is_closed
        assert not any("Force-closing stale GPT-SoVITS connection pool" in r.message for r in caplog.records)
    finally:
        new_release.set()
        await asyncio.wait_for(new_task, timeout=2.0)
        await client.aclose()
        if not new_client.is_closed:
            await new_client.aclose()


def _tone_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"".join(struct.pack("<h", int(12000 * math.sin(i / 8))) for i in range(8000)))
    return buf.getvalue()


@pytest.fixture
def seen_timeouts(monkeypatch):
    seen: list[tuple[str, dict]] = []
    wav = _tone_wav()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.extensions["timeout"])))
        if request.url.path == "/tts":
            return httpx.Response(200, content=wav)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        gsc_mod.httpx, "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
    )
    return seen


def _timeout_dict(t: httpx.Timeout) -> dict:
    return {"connect": t.connect, "read": t.read, "write": t.write, "pool": t.pool}


async def test_request_timeouts_default_to_tts_timeout(seen_timeouts):
    client = GptSovitsClient(base_url="http://engine.invalid:9880")
    try:
        await client.synthesize("こんにちは。", options={"ref_audio_path": "dummy.wav"})
        assert seen_timeouts == [("/tts", _timeout_dict(TTS_TIMEOUT))]
        assert seen_timeouts[0][1]["read"] == 300.0
        await client.control("restart")
        assert seen_timeouts[1][1]["read"] == TTS_TIMEOUT.read
        await client._request("GET", "/set_gpt_weights", timeout=SWITCH_TIMEOUT)
        assert seen_timeouts[2] == ("/set_gpt_weights", _timeout_dict(SWITCH_TIMEOUT))
    finally:
        await client.aclose()
