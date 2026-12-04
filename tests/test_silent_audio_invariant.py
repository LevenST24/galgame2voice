import struct

import pytest

from galgame2voice.services.gpt_sovits_client import (
    GptSovitsClient,
    wav_is_silent,
    wav_peak_amplitude,
)


def build_wav(samples: bytes, bits: int = 16, audio_format: int = 1, sample_rate: int = 32000, channels: int = 1) -> bytes:
    block_align = channels * (bits // 8)
    fmt = struct.pack(
        "<HHIIHH", audio_format, channels, sample_rate,
        sample_rate * block_align, block_align, bits,
    )
    chunk = b"fmt " + struct.pack("<I", len(fmt)) + fmt
    chunk += b"data" + struct.pack("<I", len(samples)) + samples
    if len(samples) % 2:
        chunk += b"\x00"
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WAVE" + chunk


class SilentTtsStubServer:
    def __init__(self, payload: bytes):
        self.payload = payload

    async def handle_request(self, method, path, json_data=None, params=None):
        import httpx
        if path == "/tts":
            return httpx.Response(status_code=200, content=self.payload)
        return httpx.Response(status_code=200, json={"status": "running"})


def _f32(*values):
    return build_wav(struct.pack(f"<{len(values)}f", *values), bits=32, audio_format=3)


UNCHECKED = object()


@pytest.mark.parametrize("wav,peak,silent", [
    (build_wav(b"\x00\x00" * 1600), 0.0, True),
    (_f32(*([0.0] * 800)), 0.0, True),
    (build_wav(struct.pack("<h", 16384) * 1600), pytest.approx(0.5, abs=1e-6), False),
    (_f32(*([0.25] * 800)), UNCHECKED, False),
    # Degenerate or unparseable payloads are not reported as silent failures.
    (b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00data\x00\x00\x00\x00", None, UNCHECKED),
    (b"not a wav at all", None, UNCHECKED),
    (b"", UNCHECKED, False),
    (build_wav(b""), None, False),
    # Mixed +0.0 / -0.0 is silent; a subnormal made only of 0x00/0x80 bytes is not.
    (_f32(*([0.0, -0.0, 0.0, -0.0] * 100)), 0.0, True),
])
def test_wav_peak_and_silence(wav, peak, silent):
    if peak is None:
        assert wav_peak_amplitude(wav) is None
    elif peak is not UNCHECKED:
        assert wav_peak_amplitude(wav) == peak
    if silent is not UNCHECKED:
        assert wav_is_silent(wav) is silent


def test_wav_silence_detects_any_nonzero_sample():
    leading_silence = build_wav(b"\x00\x00" * 4000 + struct.pack("<h", 1) + b"\x00\x00" * 100)
    subnormal = build_wav(b"\x00\x00\x00\x80" * 10 + b"\x80\x00\x00\x00", bits=32, audio_format=3)
    for wav in (leading_silence, subnormal):
        assert wav_peak_amplitude(wav) > 0.0
        assert wav_is_silent(wav) is False


def _stub_client(payload, base_url="http://mock"):
    return GptSovitsClient(base_url=base_url, server=SilentTtsStubServer(payload))


MOCK_OPTS = {"ref_audio_path": "mock.wav", "prompt_text": "mock"}


@pytest.mark.asyncio
async def test_silent_audio_raises_before_any_output_and_normal_audio_passes():
    silent = _stub_client(build_wav(b"\x00\x00" * 1600))
    with pytest.raises(RuntimeError, match="all-zero silent audio"):
        await silent.synthesize("テスト", options=MOCK_OPTS)
    chunks = []
    with pytest.raises(RuntimeError, match="all-zero silent audio"):
        async for chunk in silent.stream_tts("テスト", options=MOCK_OPTS):
            chunks.append(chunk)
    assert chunks == []
    payload = build_wav(struct.pack("<h", 8000) * 1600)
    assert await _stub_client(payload).synthesize("テスト", options=MOCK_OPTS) == payload


def _build_extensible_wav(samples: bytes, subformat: int, bits: int, sample_rate: int = 32000) -> bytes:
    block_align = bits // 8
    subformat_guid = struct.pack("<H", subformat) + b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
    fmt = (
        struct.pack("<HHIIHH", 0xFFFE, 1, sample_rate, sample_rate * block_align, block_align, bits)
        + struct.pack("<HHI", 22, bits, 0) + subformat_guid
    )
    chunk = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(samples)) + samples
    if len(samples) % 2:
        chunk += b"\x00"
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WAVE" + chunk


@pytest.mark.parametrize("samples,subformat,bits,silent", [
    (b"\x00\x00" * 400, 1, 16, True),
    (b"\x00\x00" * 200 + struct.pack("<h", 42), 1, 16, False),
    (struct.pack("<4f", 0.0, -0.0, 0.0, -0.0), 3, 32, True),
    (struct.pack("<4f", 0.0, -0.0, 0.25, 0.0), 3, 32, False),
])
def test_wav_is_silent_wave_format_extensible(samples, subformat, bits, silent):
    assert wav_is_silent(_build_extensible_wav(samples, subformat=subformat, bits=bits)) is silent


def test_wav_is_silent_bypasses_python_sample_loop(monkeypatch):
    from galgame2voice.utils import audio_spec

    def _forbid_peak(_audio: bytes):
        raise AssertionError("wav_peak_amplitude must not be called by is_silent_audio")

    monkeypatch.setattr(audio_spec, "wav_peak_amplitude", _forbid_peak)
    assert audio_spec.is_silent_audio(build_wav(b"\x00\x00" * 3200 + struct.pack("<h", 8000) * 3200)) is False
    assert audio_spec.is_silent_audio(build_wav(b"\x00\x00" * 3200)) is True


@pytest.mark.asyncio
async def test_tts_pipeline_surfaces_chinese_fp32_guidance_for_managed_and_external_engine(monkeypatch):
    from types import SimpleNamespace

    from galgame2voice.services import engine_supervisor
    from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
    from galgame2voice.utils.audio_spec import (
        SILENT_AUDIO_USER_GUIDANCE_EXTERNAL,
        SILENT_AUDIO_USER_GUIDANCE_MANAGED,
    )

    client = _stub_client(build_wav(b"\x00\x00" * 1600), "http://127.0.0.1:9880")

    class _PipelineTtsService:
        def __init__(self, inner_client):
            self.client = inner_client

        async def synthesize_to_file(self, text, options=None, **kwargs):
            await self.client.synthesize(text, options=options)
            raise AssertionError("Silent WAV must raise before writing an audio file")

    pipe = TtsStreamPipeline(_PipelineTtsService(client), "gen-silent")
    opts = MOCK_OPTS

    # App-managed engine: point to 语音服务 -> 计算方式 -> FP32 单精度.
    live_launch = SimpleNamespace(process=SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(
        engine_supervisor,
        "get_engine_supervisor",
        lambda request=None: SimpleNamespace(get_managed_launch=lambda ep: live_launch),
    )
    chunk_managed, err_managed = await pipe.synthesize_chunk("テスト", 0, dict(opts))
    assert chunk_managed is None
    assert err_managed == SILENT_AUDIO_USER_GUIDANCE_MANAGED
    assert "语音服务" in err_managed and "计算方式" in err_managed and "FP32 单精度" in err_managed and "运行状态" in err_managed

    # External engine: ask for a restart with FP32 (is_half=False).
    monkeypatch.setattr(
        engine_supervisor,
        "get_engine_supervisor",
        lambda request=None: SimpleNamespace(get_managed_launch=lambda ep: None),
    )
    chunk_ext, err_ext = await pipe.synthesize_chunk("テスト", 1, dict(opts))
    assert chunk_ext is None
    assert err_ext == SILENT_AUDIO_USER_GUIDANCE_EXTERNAL
    assert "FP32" in err_ext and "is_half=False" in err_ext
