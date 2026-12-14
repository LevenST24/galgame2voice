"""Guards the gpt_sovits_client split into errors / payload / switching modules."""

from __future__ import annotations

import struct
from pathlib import Path

import httpx
import pytest

from galgame2voice.services import (
    gpt_sovits_client as client_mod,
    gpt_sovits_errors as errors_mod,
    gpt_sovits_payload as payload_mod,
    gpt_sovits_switching as switching_mod,
)
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.utils.audio_spec import SILENT_AUDIO_ERROR

CLIENT_PATH = Path(client_mod.__file__)

ERROR_NAMES = (
    "NON_AUDIO_RESPONSE_ERROR", "MISSING_VOICE_FILE_ERROR", "ENGINE_CANNOT_READ_LOCAL_FILES_ERROR",
    "TRANSIENT_TTS_ERRORS", "describe_sovits_api_error", "describe_engine_file_error", "_tts_status_error",
    "describe_tts_synthesis_error", "missing_character_voice_message", "is_transient_tts_error",
    "_is_wav_payload", "_NON_ZERO_BYTE_RE", "_IncrementalWavPeakScanner", "_StreamAudioGate",
)
PAYLOAD_NAMES = (
    "_resolve_cleaned_tts_text", "resolve_payload_ref_audio", "build_tts_payload", "NO_REFERENCE_AUDIO_ERROR",
    "PARAM_STREAMING_MODE", "PARAM_WEIGHTS_PATH", "PARAM_REFER_AUDIO_PATH", "ENDPOINT_SET_GPT_WEIGHTS",
    "ENDPOINT_SET_SOVITS_WEIGHTS", "ENDPOINT_SET_REFER_AUDIO", "ENDPOINT_CONTROL", "ENDPOINT_TTS",
)
SWITCHING_NAMES = ("SWITCH_TIMEOUT", "GptSovitsModelSwitchMixin")


def _wav(pcm: bytes, *, fmt: int = 1, bits: int = 16) -> bytes:
    fmt_chunk = struct.pack("<HHIIHH", fmt, 1, 32000, 32000 * bits // 8, bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt_chunk)) + fmt_chunk + b"data" + struct.pack("<I", len(pcm)) + pcm
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize(
    ("module", "names"),
    [(errors_mod, ERROR_NAMES), (payload_mod, PAYLOAD_NAMES), (switching_mod, SWITCHING_NAMES)],
)
def test_client_re_exports_every_moved_symbol_by_identity(module, names) -> None:
    for name in names:
        assert getattr(client_mod, name) is getattr(module, name), name
        assert name in client_mod.__all__, name


def test_client_keeps_its_public_surface_and_mixin() -> None:
    for name in client_mod.__all__:
        assert hasattr(client_mod, name), name
    assert issubclass(GptSovitsClient, switching_mod.GptSovitsModelSwitchMixin)
    for method in ("switch_voice_profile", "_switch_voice_profile_locked", "_rollback_weights", "set_gpt_weights",
                   "set_sovits_weights", "set_refer_audio", "models_unchanged", "loads_new_weights",
                   "_request_model_state", "_set_weights"):
        assert callable(getattr(GptSovitsClient, method)), method


def test_split_modules_do_not_import_the_client() -> None:
    for module in (errors_mod, payload_mod, switching_mod):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "gpt_sovits_client import" not in source
        assert "import gpt_sovits_client" not in source


def test_client_module_stays_reduced() -> None:
    line_count = len(CLIENT_PATH.read_text(encoding="utf-8").splitlines())
    assert line_count < 900, f"gpt_sovits_client.py grew back to {line_count} lines"


@pytest.mark.parametrize("chunk", [1, 7, 44, 4096])
def test_incremental_peak_scanner_handles_split_headers_and_samples(chunk: int) -> None:
    wav = _wav(b"\x00\x00" * 50 + struct.pack("<h", -16384) + b"\x00\x00" * 10)
    scanner, buf, peak = errors_mod._IncrementalWavPeakScanner(), bytearray(), None
    for i in range(0, len(wav), chunk):
        buf.extend(wav[i:i + chunk])
        peak = scanner.scan(buf)
    assert peak == pytest.approx(0.5)


def test_incremental_peak_scanner_rejects_non_wav_and_unsupported_formats() -> None:
    assert errors_mod._IncrementalWavPeakScanner().scan(b"<html>" + b"x" * 64) is None
    assert errors_mod._IncrementalWavPeakScanner().scan(_wav(b"\x01" * 48, fmt=1, bits=8)) is None
    assert errors_mod._IncrementalWavPeakScanner().scan(_wav(struct.pack("<f", -0.25) * 4, fmt=3, bits=32)) == pytest.approx(0.25)


def test_stream_audio_gate_holds_back_silence_then_releases_prefix() -> None:
    wav = _wav(b"\x00\x00" * 100 + struct.pack("<h", 9000) * 4)
    gate = errors_mod._StreamAudioGate(max_silent_bytes=10_000)
    assert gate.feed(wav[:60]) is None and not gate.opened
    assert gate.feed(wav[60:]) == wav and gate.opened
    assert gate.feed(b"tail") == b"tail"
    assert gate.finish() is None


def test_stream_audio_gate_rejects_non_audio_and_long_silence() -> None:
    with pytest.raises(RuntimeError, match="不是音频"):
        errors_mod._StreamAudioGate(10_000).feed(b"<!doctype html><html>")
    silent = _wav(b"\x00\x00" * 200)
    with pytest.raises(RuntimeError) as exc_info:
        errors_mod._StreamAudioGate(max_silent_bytes=128).feed(silent)
    assert str(exc_info.value) == SILENT_AUDIO_ERROR
    short_silent = errors_mod._StreamAudioGate(max_silent_bytes=10_000)
    assert short_silent.feed(silent) is None
    with pytest.raises(RuntimeError) as exc_info:
        short_silent.finish()
    assert str(exc_info.value) == SILENT_AUDIO_ERROR
    assert errors_mod._StreamAudioGate(10_000).finish() is None


def test_error_descriptions_and_status_errors(tmp_path: Path) -> None:
    assert errors_mod.describe_sovits_api_error(None) is None
    assert errors_mod.describe_sovits_api_error("CUDA out of memory") is not None
    assert "版本不匹配" in errors_mod.describe_sovits_api_error("KeyError: b'05'")
    missing = "FileNotFoundError: [Errno 2] No such file or directory"
    assert errors_mod.describe_sovits_api_error(missing) == errors_mod.MISSING_VOICE_FILE_ERROR
    local_file = tmp_path / "ref.wav"
    local_file.write_bytes(b"x")
    assert errors_mod.describe_engine_file_error(missing, local_file) == errors_mod.ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    assert errors_mod.describe_engine_file_error(missing, tmp_path / "gone.wav") == errors_mod.MISSING_VOICE_FILE_ERROR
    exc = errors_mod._tts_status_error(400, missing, {"ref_audio_path": str(local_file)})
    assert str(exc) == errors_mod.ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    exc = errors_mod._tts_status_error(500, "boom", {})
    assert str(exc) == "TTS synthesis failed with status 500: boom"
    assert errors_mod.describe_tts_synthesis_error(RuntimeError(errors_mod.NON_AUDIO_RESPONSE_ERROR)) == errors_mod.NON_AUDIO_RESPONSE_ERROR
    assert errors_mod.describe_tts_synthesis_error(exc) is None
    assert errors_mod.describe_tts_synthesis_error("unrelated") is None


def test_transient_error_heuristic_matches_client_static_method() -> None:
    cases = [
        (httpx.ConnectTimeout("t"), True),
        (httpx.ReadTimeout("t"), True),
        (RuntimeError("TTS synthesis failed with status 503: busy"), True),
        (RuntimeError("TTS synthesis failed with status 400: bad"), False),
        (ValueError("status 500"), False),
    ]
    for exc, expected in cases:
        assert errors_mod.is_transient_tts_error(exc) is expected
        assert GptSovitsClient._is_transient(exc) is expected


def test_resolve_cleaned_text_reuses_matching_cache_and_honours_injected_normalizer() -> None:
    opts = {"_normalized_text": "cached", "_normalized_source_text": "src"}
    assert payload_mod._resolve_cleaned_tts_text("src", opts) == "cached"
    assert payload_mod._resolve_cleaned_tts_text("other", opts, lambda t: f"norm:{t}") == "norm:other"
    assert payload_mod._resolve_cleaned_tts_text("x", {"_normalized_text": "legacy"}) == "legacy"


@pytest.mark.asyncio
async def test_client_normalizer_patch_still_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(client_mod, "normalize_japanese_for_tts", lambda t: calls.append(t) or "")
    with pytest.raises(ValueError, match="empty after cleaning"):
        async for _ in GptSovitsClient(server=object()).stream_tts("（笑う）"):
            pass
    assert calls == ["（笑う）"]


def test_resolve_payload_ref_audio_edge_cases(tmp_path: Path) -> None:
    assert payload_mod.resolve_payload_ref_audio("") == ""
    assert payload_mod.resolve_payload_ref_audio("  '' ", profile_resolved=True) == ""
    ref = tmp_path / "voice.wav"
    ref.write_bytes(b"RIFF")
    assert Path(payload_mod.resolve_payload_ref_audio(f'"{ref}"', profile_resolved=True)) == ref.resolve()
    missing = "characters/nobody/refs/none.wav"
    assert payload_mod.resolve_payload_ref_audio(missing) == missing
    assert payload_mod.resolve_payload_ref_audio(missing, profile_resolved=True) == missing
    assert GptSovitsClient._resolve_payload_ref_audio(missing) == missing


def test_build_tts_payload_uses_loaded_prompt_unless_profile_resolved() -> None:
    payload = payload_mod.build_tts_payload(
        "こんにちは", {}, current_refer_audio="loaded.wav", current_refer_text="loaded text",
        current_refer_language="zh", resolve_ref_audio=lambda ref, profile_resolved=False: f"R({ref},{profile_resolved})",
    )
    assert (payload["ref_audio_path"], payload["prompt_text"], payload["prompt_lang"]) == ("R(loaded.wav,False)", "loaded text", "zh")
    assert payload[payload_mod.PARAM_STREAMING_MODE] is False
    with pytest.raises(ValueError) as exc_info:
        payload_mod.build_tts_payload("テスト", {"ref_audio_path": "", "_profile_prompt_resolved": True},
                                      current_refer_audio="loaded.wav")
    assert str(exc_info.value) == payload_mod.NO_REFERENCE_AUDIO_ERROR
    with pytest.raises(ValueError):
        payload_mod.build_tts_payload("テスト", {})


def test_client_build_tts_payload_delegates_with_overridable_ref_resolution() -> None:
    class _Client(GptSovitsClient):
        @classmethod
        def _resolve_payload_ref_audio(cls, ref_audio: str, *, profile_resolved: bool = False) -> str:
            return f"custom:{ref_audio}"

    client = _Client()
    client.current_refer_audio, client.current_refer_text, client.current_refer_language = "cur.wav", "cur", "en"
    payload = client._build_tts_payload("hello", {})
    assert (payload["ref_audio_path"], payload["prompt_text"], payload["prompt_lang"]) == ("custom:cur.wav", "cur", "en")
