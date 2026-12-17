"""Unit tests for gpt_sovits_errors WAV peak/gate and engine_recovery log parsing."""

from pathlib import Path
import struct

import pytest

from galgame2voice.services.engine_recovery import (
    ENGINE_GENERIC_FAILURE_MESSAGE,
    ENGINE_LOG_START,
    ENGINE_ON_HOST_PYTHON,
    engine_failure_message,
)
from galgame2voice.services.gpt_sovits_errors import (
    NON_AUDIO_RESPONSE_ERROR,
    _IncrementalWavPeakScanner,
    _StreamAudioGate,
)
from galgame2voice.utils.audio_spec import SILENT_AUDIO_ERROR


def _make_wav(pcm: bytes, *, fmt: int = 1, bits: int = 16, extra_chunk: bytes = b"") -> bytes:
    align = max(1, bits // 8)
    fmt_body = struct.pack("<HHIIHH", fmt, 1, 22050, 22050 * align, align, bits)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<I", len(pcm)) + pcm
    body = fmt_chunk + extra_chunk + data_chunk
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


def test_incremental_wav_peak_scanner_pcm16_clipped_and_partial_bytes() -> None:
    scanner = _IncrementalWavPeakScanner()
    wav = _make_wav(b"\x00\x00" * 4 + struct.pack("<h", -32768) + b"\x00\x00")
    buf = bytearray()

    # Truncated header (< 44 bytes) returns None.
    buf.extend(wav[:20])
    assert scanner.scan(buf) is None

    # Silent prefix returns 0.0.
    buf.extend(wav[20:48])
    assert scanner.scan(buf) == 0.0

    # Odd byte of a 16-bit sample does not crash or advance past complete sample.
    buf.extend(wav[48:53])
    assert scanner.scan(buf) == 0.0

    # Completing the -32768 sample yields clipped peak 1.0.
    buf.extend(wav[53:54])
    peak = scanner.scan(buf)
    assert peak == pytest.approx(1.0)


def test_incremental_wav_peak_scanner_float32_and_odd_chunk_padding() -> None:
    # Odd-sized JUNK chunk (3 bytes + 1 pad byte) before data.
    junk = b"JUNK" + struct.pack("<I", 3) + b"abc\x00"
    wav = _make_wav(struct.pack("<f", -0.25) * 2, fmt=3, bits=32, extra_chunk=junk)
    assert _IncrementalWavPeakScanner().scan(wav) == pytest.approx(0.25)


def test_incremental_wav_peak_scanner_rejects_non_wav_and_unsupported_fmt() -> None:
    assert _IncrementalWavPeakScanner().scan(b"<html>" + b"x" * 64) is None
    assert _IncrementalWavPeakScanner().scan(_make_wav(b"\x01" * 16, fmt=1, bits=8)) is None


def test_stream_audio_gate_holds_silent_prefix_then_opens() -> None:
    gate = _StreamAudioGate(max_silent_bytes=1024)
    wav = _make_wav(b"\x00\x00" * 4 + struct.pack("<h", 1000) + b"\x01\x00")

    assert gate.feed(wav[:30]) is None
    assert gate.feed(wav[30:48]) is None
    assert not gate.opened

    flushed = gate.feed(wav[48:])
    assert gate.opened
    assert flushed == wav
    assert gate.feed(b"\x02\x00") == b"\x02\x00"
    assert gate.finish() is None


def test_stream_audio_gate_rejects_non_audio_and_silence() -> None:
    gate_html = _StreamAudioGate(max_silent_bytes=1024)
    with pytest.raises(RuntimeError) as exc_info:
        gate_html.feed(b"<html><body>bad</body></html>")
    assert str(exc_info.value) == NON_AUDIO_RESPONSE_ERROR

    gate_silent_limit = _StreamAudioGate(max_silent_bytes=50)
    silent_wav = _make_wav(b"\x00\x00" * 16)
    with pytest.raises(RuntimeError) as exc_info:
        gate_silent_limit.feed(silent_wav)
    assert str(exc_info.value) == SILENT_AUDIO_ERROR

    gate_finish_silent = _StreamAudioGate(max_silent_bytes=1024)
    assert gate_finish_silent.feed(silent_wav) is None
    with pytest.raises(RuntimeError) as exc_info:
        gate_finish_silent.finish()
    assert str(exc_info.value) == SILENT_AUDIO_ERROR


@pytest.mark.parametrize(
    ("log_text", "expected_substr"),
    [
        ("OSError: [WinError 1455] 页面文件太小", "页面文件"),
        ("RuntimeError: paging file is too small", "页面文件"),
        ("RuntimeError: DefaultCPUAllocator: not enough memory", "系统内存不足"),
        ("MemoryError", "系统内存不足"),
        ("torch.cuda.OutOfMemoryError: CUDA out of memory", "显存不足"),
        ("CUDA OOM while allocating", "显存不足"),
        (f"{ENGINE_ON_HOST_PYTHON}\nModuleNotFoundError: No module named 'torch'", "本程序自己的 Python"),
        ("ModuleNotFoundError: No module named 'torch'", "运行环境不完整"),
        ("ImportError: DLL load failed while importing _C", "运行环境不完整"),
        ("FileNotFoundError: [Errno 2] No such file or directory: 'a.ckpt'", "缺少模型或配置文件"),
        ("PermissionError: [Errno 13] Permission denied: 'logs'", "无法读写当前目录"),
        ("Something unexpected happened", ENGINE_GENERIC_FAILURE_MESSAGE),
    ],
)
def test_engine_failure_message_branches(tmp_path: Path, log_text: str, expected_substr: str) -> None:
    log_path = tmp_path / "gpt_sovits.log"
    log_path.write_text(f"{ENGINE_LOG_START}\n{log_text}\n", encoding="utf-8")
    assert expected_substr in engine_failure_message(log_path)


def test_engine_failure_message_mixed_utf8_gb18030_and_multi_start(tmp_path: Path) -> None:
    log_path = tmp_path / "gpt_sovits.log"
    # Earlier run had CUDA OOM; latest run has GB18030-encoded WinError 1455.
    raw = (
        f"{ENGINE_LOG_START}\nCUDA out of memory\n".encode("utf-8")
        + f"{ENGINE_LOG_START}\n".encode("utf-8")
        + "OSError: [WinError 1455] 页面文件太小\n".encode("gb18030")
    )
    log_path.write_bytes(raw)
    msg = engine_failure_message(log_path)
    assert "页面文件" in msg
    assert "显存不足" not in msg


def test_engine_failure_message_missing_log_fallback(tmp_path: Path) -> None:
    assert engine_failure_message(tmp_path / "missing.log") == ENGINE_GENERIC_FAILURE_MESSAGE
