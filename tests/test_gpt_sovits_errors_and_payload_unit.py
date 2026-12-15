"""Unit tests for galgame2voice.services.gpt_sovits_errors and gpt_sovits_payload."""

from __future__ import annotations

import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from galgame2voice.services import gpt_sovits_errors as err_mod
from galgame2voice.services import gpt_sovits_payload as payload_mod


def _make_pcm16_wav(samples: list[int], *, extra_chunk: bytes = b"") -> bytes:
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    fmt = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    body = b"fmt " + struct.pack("<I", len(fmt)) + fmt + extra_chunk + b"data" + struct.pack("<I", len(pcm)) + pcm
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


def _make_float32_wav(samples: list[float]) -> bytes:
    pcm = struct.pack(f"<{len(samples)}f", *samples)
    fmt = struct.pack("<HHIIHH", 3, 1, 16000, 64000, 4, 32)
    body = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(pcm)) + pcm
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


# ---------------------------------------------------------------------------
# gpt_sovits_errors: WAV payload & incremental scanner / stream gate
# ---------------------------------------------------------------------------


def test_is_wav_payload_variants():
    assert err_mod._is_wav_payload(b"RIFF\x00\x00\x00\x00WAVE") is True
    assert err_mod._is_wav_payload(bytearray(b"RIFF1234WAVEextra")) is True
    assert err_mod._is_wav_payload(b"RIFF\x00\x00\x00\x00") is False
    assert err_mod._is_wav_payload(b"<html>not wav</html>") is False


def test_incremental_wav_peak_scanner_pcm16_and_incremental():
    wav = _make_pcm16_wav([0, 0, -16384, 8192])
    scanner = err_mod._IncrementalWavPeakScanner()

    # Too short for header
    assert scanner.scan(wav[:20]) is None
    # Header + silent samples
    peak_silent = scanner.scan(wav[:48])
    assert peak_silent == 0.0
    # Feed remaining bytes (non-zero -16384 -> 0.5)
    peak_audible = scanner.scan(wav)
    assert peak_audible == pytest.approx(0.5)


def test_incremental_wav_peak_scanner_float32_and_extensible():
    wav_f32 = _make_float32_wav([0.0, -0.25, 0.125])
    scanner = err_mod._IncrementalWavPeakScanner()
    assert scanner.scan(wav_f32) == pytest.approx(0.25)

    # WAVE_FORMAT_EXTENSIBLE (0xFFFE) with subformat=1 (PCM) at fmt_start + 24
    pcm = struct.pack("<2h", 0, 32767)
    fmt_ext = struct.pack("<HHIIHH", 0xFFFE, 1, 16000, 32000, 2, 16) + struct.pack("<HHI", 22, 16, 0) + struct.pack("<H", 1) + b"\x00" * 14
    body = b"fmt " + struct.pack("<I", len(fmt_ext)) + fmt_ext + b"data" + struct.pack("<I", len(pcm)) + pcm
    wav_ext = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body
    scanner_ext = err_mod._IncrementalWavPeakScanner()
    assert scanner_ext.scan(wav_ext) == pytest.approx(32767 / 32768.0)


def test_incremental_wav_peak_scanner_rejects_non_wav_and_unsupported_bits():
    scanner = err_mod._IncrementalWavPeakScanner()
    assert scanner.scan(b"NOT_RIFF" + b"\x00" * 40) is None
    assert scanner._unsupported is True

    # 8-bit PCM is unsupported by incremental scanner
    fmt8 = struct.pack("<HHIIHH", 1, 1, 16000, 16000, 1, 8)
    body8 = b"fmt " + struct.pack("<I", len(fmt8)) + fmt8 + b"data" + struct.pack("<I", 4) + b"\x80\x80\x80\x80"
    wav8 = b"RIFF" + struct.pack("<I", 4 + len(body8)) + b"WAVE" + body8
    scanner8 = err_mod._IncrementalWavPeakScanner()
    assert scanner8.scan(wav8) is None
    assert scanner8._unsupported is True


def test_stream_audio_gate_opens_on_audible_and_passes_subsequent_chunks():
    wav = _make_pcm16_wav([0, 0, 16384])
    gate = err_mod._StreamAudioGate(max_silent_bytes=1024)

    assert gate.feed(wav[:16]) is None
    assert gate.opened is False

    out = gate.feed(wav[16:])
    assert out == wav
    assert gate.opened is True
    assert gate.feed(b"\x01\x02") == b"\x01\x02"
    assert gate.finish() is None


def test_stream_audio_gate_rejects_non_audio_and_silence():
    gate_html = err_mod._StreamAudioGate(max_silent_bytes=1024)
    with pytest.raises(RuntimeError, match="不是音频"):
        gate_html.feed(b"<html>502 Bad Gateway</html>")

    silent_wav = _make_pcm16_wav([0] * 100)
    gate_silent = err_mod._StreamAudioGate(max_silent_bytes=64)
    with pytest.raises(RuntimeError, match="all-zero silent audio"):
        gate_silent.feed(silent_wav)

    gate_finish_silent = err_mod._StreamAudioGate(max_silent_bytes=4096)
    assert gate_finish_silent.feed(silent_wav) is None
    with pytest.raises(RuntimeError, match="all-zero silent audio"):
        gate_finish_silent.finish()

    gate_finish_short_non_wav = err_mod._StreamAudioGate(max_silent_bytes=4096)
    assert gate_finish_short_non_wav.feed(b"err") is None
    with pytest.raises(RuntimeError, match="不是音频"):
        gate_finish_short_non_wav.finish()


# ---------------------------------------------------------------------------
# gpt_sovits_errors: error classification & guidance
# ---------------------------------------------------------------------------


def test_is_transient_tts_error():
    assert err_mod.is_transient_tts_error(httpx.ConnectTimeout("timeout")) is True
    assert err_mod.is_transient_tts_error(httpx.NetworkError("reset")) is True
    assert err_mod.is_transient_tts_error(RuntimeError("TTS synthesis failed with status 502: bad gateway")) is True
    assert err_mod.is_transient_tts_error(RuntimeError("TTS synthesis failed with status 400: bad request")) is False
    assert err_mod.is_transient_tts_error(ValueError("other")) is False


@pytest.mark.parametrize(
    ("detail", "expected_substr"),
    [
        (None, None),
        ("", None),
        ("std::bad_alloc", "电脑内存不足"),
        ("CUDA out of memory", "显存不足"),
        ("底模缺失", "v3/v4 底模"),
        ("Error(s) in loading state_dict: size mismatch", "版本不匹配"),
        ("KeyError: b'05'", "版本不匹配"),
        ("refer audio must be 3-10 second", "3–10 秒"),
        ("SoundfileError: Format not recognised", "格式不受支持"),
        ("FileNotFoundError: [Errno 2] No such file or directory", err_mod.MISSING_VOICE_FILE_ERROR),
        ("lang 'xx' is not supported", "语言代码"),
        ("EOFError: Ran out of input", "不完整或已损坏"),
        ("some completely unknown error", None),
    ],
)
def test_describe_sovits_api_error(detail: str | None, expected_substr: str | None):
    res = err_mod.describe_sovits_api_error(detail)
    if expected_substr is None:
        assert res is None
    else:
        assert res is not None and expected_substr in res


def test_describe_engine_file_error_and_tts_status_error(tmp_path: Path):
    existing = tmp_path / "ref.wav"
    existing.write_bytes(b"RIFF")

    assert (
        err_mod.describe_engine_file_error("No such file or directory", str(existing))
        == err_mod.ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    )
    assert (
        err_mod.describe_engine_file_error("No such file or directory", str(tmp_path / "missing.wav"))
        == err_mod.MISSING_VOICE_FILE_ERROR
    )
    assert "显存不足" in (err_mod.describe_engine_file_error("CUDA out of memory", str(existing)) or "")

    e1 = err_mod._tts_status_error(400, "No such file or directory", {"ref_audio_path": str(existing)})
    assert str(e1) == err_mod.ENGINE_CANNOT_READ_LOCAL_FILES_ERROR

    e2 = err_mod._tts_status_error(400, "bad input", {"ref_audio_path": str(tmp_path / "missing.wav")})
    assert str(e2) == "TTS synthesis failed with status 400: bad input"


def test_describe_tts_synthesis_error():
    assert err_mod.describe_tts_synthesis_error(err_mod.NON_AUDIO_RESPONSE_ERROR) == err_mod.NON_AUDIO_RESPONSE_ERROR
    assert (
        err_mod.describe_tts_synthesis_error(err_mod.ENGINE_CANNOT_READ_LOCAL_FILES_ERROR)
        == err_mod.ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    )
    assert "显存不足" in (err_mod.describe_tts_synthesis_error("TTS synthesis failed with status 500: out of memory") or "")
    assert err_mod.describe_tts_synthesis_error("unrelated") is None
    assert err_mod.describe_tts_synthesis_error(None) is None


def test_missing_character_voice_message(tmp_path: Path):
    chars_dir = tmp_path / "characters"
    chars_dir.mkdir()
    existing = chars_dir / "ok.wav"
    existing.write_bytes(b"RIFF")
    outside = tmp_path / "outside.wav"

    fake_settings = SimpleNamespace(project_root=tmp_path, characters_dir=chars_dir)
    with patch.object(err_mod, "get_settings", return_value=fake_settings):
        msg = err_mod.missing_character_voice_message(
            {"name": "Sakura", "ref_audio_path": "characters/missing.wav"}
        )
        assert msg is not None and "Sakura" in msg

        assert err_mod.missing_character_voice_message({"ref_audio_path": str(existing)}) is None
        assert err_mod.missing_character_voice_message({"ref_audio_path": str(outside)}) is None


# ---------------------------------------------------------------------------
# gpt_sovits_payload: text cleaning, ref audio resolution, payload building
# ---------------------------------------------------------------------------


def test_resolve_cleaned_tts_text():
    norm = MagicMock(side_effect=lambda s: f"norm:{s}")
    assert payload_mod._resolve_cleaned_tts_text("hello", {"_normalized_text": "cached"}, normalize=norm) == "cached"
    norm.assert_not_called()

    assert (
        payload_mod._resolve_cleaned_tts_text(
            "hello",
            {"_normalized_text": "cached", "_normalized_source_text": "other"},
            normalize=norm,
        )
        == "norm:hello"
    )
    norm.assert_called_once_with("hello")


def test_resolve_payload_ref_audio_profile_and_fallback(tmp_path: Path):
    assert payload_mod.resolve_payload_ref_audio("") == ""

    audio_file = tmp_path / "audio" / "sample.wav"
    audio_file.parent.mkdir(parents=True)
    audio_file.write_bytes(b"RIFF")

    fake_settings = SimpleNamespace(
        project_root=tmp_path,
        audio_dir=tmp_path / "audio",
        characters_dir=tmp_path / "characters",
    )
    with patch.object(payload_mod, "get_settings", return_value=fake_settings):
        assert payload_mod.resolve_payload_ref_audio(f"'{audio_file}'", profile_resolved=True) == str(
            audio_file.resolve()
        )
        assert payload_mod.resolve_payload_ref_audio("sample.wav", profile_resolved=True) == str(
            audio_file.resolve()
        )

    with patch.object(payload_mod, "resolve_existing_audio_path", return_value=audio_file):
        assert payload_mod.resolve_payload_ref_audio("sample.wav", profile_resolved=False) == str(
            audio_file.resolve()
        )

    with patch.object(payload_mod, "resolve_existing_audio_path", return_value=None):
        assert payload_mod.resolve_payload_ref_audio("missing.wav", profile_resolved=False) == "missing.wav"


def test_build_tts_payload_requires_ref_audio():
    with pytest.raises(ValueError, match="尚未配置角色包或参考音频"):
        payload_mod.build_tts_payload("こんにちは", options={})


def test_build_tts_payload_uses_current_refer_and_profile_resolved():
    fake_scheduler = MagicMock()
    fake_scheduler.compute_batch_size.return_value = 4

    with (
        patch.object(payload_mod, "get_batch_scheduler", return_value=fake_scheduler),
        patch.object(payload_mod, "validate_reference_audio", return_value=(False, "missing")),
    ):
        payload = payload_mod.build_tts_payload(
            "こんにちは",
            options={"speed_factor": 1.2, "streaming_mode": True},
            current_refer_audio="ref.wav",
            current_refer_text="prompt",
            current_refer_language="zh",
            resolve_ref_audio=lambda p, profile_resolved=False: f"/abs/{p}",
        )

    assert payload["ref_audio_path"] == "/abs/ref.wav"
    assert payload["prompt_text"] == "prompt"
    assert payload["prompt_lang"] == "zh"
    assert payload["batch_size"] == 4
    assert payload["streaming_mode"] is True

    with (
        patch.object(payload_mod, "get_batch_scheduler", return_value=fake_scheduler),
        patch.object(payload_mod, "validate_reference_audio", return_value=(True, "")),
    ):
        pinned = payload_mod.build_tts_payload(
            "テスト",
            options={
                "_profile_prompt_resolved": True,
                "ref_audio_path": "char.wav",
                "prompt_text": "",
                "prompt_lang": "en",
            },
            current_refer_audio="old.wav",
            current_refer_text="old prompt",
            current_refer_language="ja",
            resolve_ref_audio=lambda p, profile_resolved=False: p,
        )

    assert pinned["ref_audio_path"] == "char.wav"
    assert pinned["prompt_text"] == ""
    assert pinned["prompt_lang"] == "en"
