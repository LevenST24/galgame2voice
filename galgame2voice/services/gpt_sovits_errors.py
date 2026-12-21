"""
GPT-SoVITS engine error guidance and response validation.

Turns api_v2 error bodies into actionable Chinese guidance and checks that a /tts
response really is non-silent WAV audio before it is saved, cached or streamed.
Stateless: imported by gpt_sovits_client (which re-exports every name here).
"""

import array
import os
from pathlib import Path
import re
import struct
import sys
from typing import Any

import httpx

from galgame2voice.config import get_settings
from galgame2voice.services.audio_identity import database_scope
from galgame2voice.utils.audio_spec import SILENT_AUDIO_ERROR, wav_is_silent

# api_v2 answers /tts with WAV by default; any other 200 body (a proxy's sign-in page,
# another web app on the same port) must not be saved or cached as audio.
NON_AUDIO_RESPONSE_ERROR = (
    "语音引擎返回的内容不是音频（可能是网页或错误信息），已丢弃。"
    "请确认语音引擎地址指向 GPT-SoVITS 的 api_v2 服务（默认 http://127.0.0.1:9880）后重试。"
)


MISSING_VOICE_FILE_ERROR = (
    "语音引擎找不到所选音色的模型或参考音频文件（可能被移动、改名或删除）。"
    "请在「设置中心 → 角色与会话」重新选择音色、重新导入角色包，或重新创建自定义音色。"
)
# api_v2 opens the path it is sent on its own disk, so an engine on another PC, in WSL or
# on the Docker host reports this computer's intact files as missing.
ENGINE_CANNOT_READ_LOCAL_FILES_ERROR = (
    "语音引擎找不到这台电脑上的音色文件，文件本身都还在。"
    "GPT-SoVITS 按文件路径读取模型和参考音频；引擎运行在另一台电脑、WSL 或 Docker 容器里时，"
    "需要让它在同样的路径下也能读到这些文件，否则请把引擎和本程序放在同一台电脑上。文字聊天可继续使用。"
)

# Network-level failures worth one more synthesis attempt; HTTP 4xx never are.
TRANSIENT_TTS_ERRORS = (
    httpx.NetworkError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout,
    httpx.PoolTimeout, httpx.RemoteProtocolError,
)


def _is_wav_payload(data: bytes | bytearray) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


_NON_ZERO_BYTE_RE = re.compile(rb"[^\x00]")


class _IncrementalWavPeakScanner:
    """Incrementally scans newly arrived WAV PCM bytes for non-zero peak amplitude in O(N) total time."""

    __slots__ = (
        "_header_parsed",
        "_unsupported",
        "_audio_format",
        "_sample_width",
        "_data_offset",
        "_data_end_limit",
        "_scanned_offset",
        "_max_peak",
    )

    def __init__(self) -> None:
        self._header_parsed: bool = False
        self._unsupported: bool = False
        self._audio_format: int = 0
        self._sample_width: int = 0
        self._data_offset: int = 0
        self._data_end_limit: int = 0
        self._scanned_offset: int = 0
        self._max_peak: float | None = None

    def _try_parse_header(self, buf: bytearray | bytes | memoryview) -> bool:
        if self._header_parsed:
            return not self._unsupported
        buf_len = len(buf)
        if buf_len < 44:
            return False
        if buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
            self._header_parsed = True
            self._unsupported = True
            return False

        pos = 12
        fmt_start: int | None = None
        fmt_len = 0
        while pos + 8 <= buf_len:
            chunk_id = bytes(buf[pos : pos + 4])
            chunk_size = int.from_bytes(buf[pos + 4 : pos + 8], "little")
            chunk_data_start = pos + 8
            if chunk_id == b"fmt ":
                if chunk_data_start + chunk_size > buf_len:
                    return False
                fmt_start = chunk_data_start
                fmt_len = chunk_size
            elif chunk_id == b"data":
                self._header_parsed = True
                if fmt_start is None or fmt_len < 16:
                    self._unsupported = True
                    return False
                audio_format, _channels, _rate, _byte_rate, _align, bits = struct.unpack_from(
                    "<HHIIHH", buf, fmt_start
                )
                if audio_format == 0xFFFE and fmt_len >= 26:
                    audio_format = struct.unpack_from("<H", buf, fmt_start + 24)[0]
                if audio_format == 1 and bits == 16:
                    self._audio_format = 1
                    self._sample_width = 2
                elif audio_format == 3 and bits == 32:
                    self._audio_format = 3
                    self._sample_width = 4
                else:
                    self._unsupported = True
                    return False
                self._data_offset = chunk_data_start
                self._data_end_limit = chunk_data_start + chunk_size
                self._scanned_offset = chunk_data_start
                return True
            next_pos = chunk_data_start + chunk_size + (chunk_size & 1)
            if next_pos > buf_len:
                return False
            pos = next_pos
        return False

    def scan(self, buf: bytearray | bytes | memoryview) -> float | None:
        if not self._try_parse_header(buf):
            return None

        available_end = min(len(buf), self._data_end_limit)
        new_bytes = available_end - self._scanned_offset
        sample_width = self._sample_width
        complete_bytes = (new_bytes // sample_width) * sample_width
        if complete_bytes > 0:
            mv = memoryview(buf)[self._scanned_offset : self._scanned_offset + complete_bytes]
            if _NON_ZERO_BYTE_RE.search(mv) is None:
                chunk_peak = 0.0
            elif self._audio_format == 1:
                samples = array.array("h")
                samples.frombytes(mv)
                if sys.byteorder == "big":
                    samples.byteswap()
                chunk_peak = max(abs(min(samples)), abs(max(samples))) / 32768.0
            else:
                float_samples = array.array("f")
                float_samples.frombytes(mv)
                if sys.byteorder == "big":
                    float_samples.byteswap()
                chunk_peak = max(abs(s) for s in float_samples)
            self._max_peak = chunk_peak if self._max_peak is None else max(self._max_peak, chunk_peak)
            self._scanned_offset += complete_bytes
        return self._max_peak


class _StreamAudioGate:
    """Holds streamed /tts bytes back until the WAV proves audible, rejecting non-audio bodies.

    feed() returns the bytes to forward (the whole held-back prefix once a non-zero sample
    arrives, then each chunk unchanged) or None while still holding back. finish() validates
    and returns whatever is still held back when the upstream stream ends.
    """

    __slots__ = ("_buffer", "_scanner", "_max_silent_bytes", "opened")

    def __init__(self, max_silent_bytes: int) -> None:
        self._buffer = bytearray()
        self._scanner = _IncrementalWavPeakScanner()
        self._max_silent_bytes = max_silent_bytes
        self.opened = False

    def feed(self, chunk: bytes) -> bytes | None:
        if self.opened:
            return chunk
        buf = self._buffer
        buf.extend(chunk)
        if len(buf) >= 12 and not _is_wav_payload(buf[:12]):
            raise RuntimeError(NON_AUDIO_RESPONSE_ERROR)
        peak = self._scanner.scan(buf)
        if peak is not None and peak > 0.0:
            self.opened = True
            held = bytes(buf)
            buf.clear()
            return held
        if len(buf) >= self._max_silent_bytes:
            raise RuntimeError(SILENT_AUDIO_ERROR)
        return None

    def finish(self) -> bytes | None:
        if self.opened or not self._buffer:
            return None
        held = bytes(self._buffer)
        if not _is_wav_payload(held):
            raise RuntimeError(NON_AUDIO_RESPONSE_ERROR)
        if wav_is_silent(held):
            raise RuntimeError(SILENT_AUDIO_ERROR)
        return held


def is_transient_tts_error(exc: Exception) -> bool:
    """Heuristic: network-level errors are transient; HTTP 4xx are not."""
    if isinstance(exc, TRANSIENT_TTS_ERRORS):
        return True
    return isinstance(exc, RuntimeError) and "status 5" in str(exc)


def describe_sovits_api_error(detail: str | None) -> str | None:
    """Translates GPT-SoVITS api_v2 HTTP 400 error bodies into actionable Chinese guidance."""
    text = (detail or "").lower()
    if not text:
        return None
    if any(k in text for k in ("defaultcpuallocator", "not enough memory", "can't allocate memory", "std::bad_alloc")):
        return "电脑内存不足，语音没能合成。请关闭占用内存的程序，或缩短这句台词后再试。"
    if "out of memory" in text:
        return "语音引擎显存不足。请关闭其他占用显存的程序，或在「设置中心 → 语音服务 → 计算方式」改选「CPU 模式」后到「运行状态」重启引擎。"
    if "底模缺失" in text:
        return "语音引擎目录缺少 v3/v4 底模，无法加载该角色的 v3/v4 模型。请重新完整解压 GPT-SoVITS 整合包，或在「设置中心 → 语音服务」改选完整的引擎目录。"
    # Engines older than the weights fail on the 2-byte version head (KeyError b'05')
    # or, before heads existed, while unpickling the file.
    if (any(k in text for k in ("size mismatch", "loading state_dict", "missing key(s) in state_dict", "unexpected key(s) in state_dict",
                                "unpickling", "invalid load key", "head2version"))
            or re.search(r"b'0\d'", text)):
        return "角色模型权重与当前 GPT-SoVITS 引擎版本不匹配（常见于 v2、v2Pro、v3、v4 混用，或引擎版本过旧）。请升级 GPT-SoVITS 整合包，或在「设置中心 → 语音服务」改选与模型匹配的引擎目录，或在「角色与会话」切换兼容音色。"
    if any(k in text for k in ("3-10 second", "3~10", "3-10秒", "3～10")):
        return "参考音频时长不在 3–10 秒范围内，语音引擎已拒绝。请在「设置中心 → 角色与会话」更换 3–10 秒的参考音频或切换其他音色。"
    if any(
        k in text
        for k in (
            "format not recognised",
            "unsupported encoding",
            "unsupported format",
            "unsupported audio",
            "malformed file",
            "unknown format",
            "unimplemented format",
        )
    ):
        return "语音引擎读不出这段参考音频（格式不受支持或文件已损坏），请转成 wav 后重新创建音色。"
    if any(k in text for k in ("no such file or directory", "filenotfounderror", "error opening", "cannot find the path")):
        return MISSING_VOICE_FILE_ERROR
    if "is not supported" in text and "lang" in text:
        return "语音引擎不认识这个音色的语言代码。请检查角色包 manifest.json 里情感的语言字段（lang），改为 ja、zh 或 en 后，在「设置中心 → 角色与会话」点「扫描」。"
    # torch.load on an empty or truncated .pth/.ckpt (interrupted copy or extract)
    if any(k in text for k in ("ran out of input", "invalid load key", "failed finding central directory", "pytorchstreamreader")):
        return "模型文件不完整或已损坏（可能没复制完或解压失败），语音引擎无法读取。请在「设置中心 → 角色与会话」的「语音权重」里换一个文件，或重新导入该角色包。"
    return None


def describe_engine_file_error(detail: str | None, sent_path: Any) -> str | None:
    """Like describe_sovits_api_error, but a 'missing' file that exists here means the engine runs elsewhere."""
    message = describe_sovits_api_error(detail)
    if message == MISSING_VOICE_FILE_ERROR:
        try:
            p = Path(str(sent_path or ""))
            if p.is_absolute() and p.is_file():
                return ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
        except (OSError, ValueError):
            pass
    return message


def _tts_status_error(status_code: int, detail: str, payload: dict[str, Any]) -> RuntimeError:
    if describe_engine_file_error(detail, payload.get("ref_audio_path")) == ENGINE_CANNOT_READ_LOCAL_FILES_ERROR:
        return RuntimeError(ENGINE_CANNOT_READ_LOCAL_FILES_ERROR)
    return RuntimeError(f"TTS synthesis failed with status {status_code}: {detail}")


def describe_tts_synthesis_error(exc_or_msg: Exception | str | None) -> str | None:
    """Translates non-audio or GPT-SoVITS /tts HTTP error responses into Chinese guidance."""
    raw = str(exc_or_msg or "")
    if NON_AUDIO_RESPONSE_ERROR in raw:
        return NON_AUDIO_RESPONSE_ERROR
    if ENGINE_CANNOT_READ_LOCAL_FILES_ERROR in raw:
        return ENGINE_CANNOT_READ_LOCAL_FILES_ERROR
    if raw.startswith("TTS synthesis failed with status"):
        return describe_sovits_api_error(raw)
    return None


def missing_character_voice_message(target: Any) -> str | None:
    """Explain a failed switch when a profile's file under characters/ is missing."""
    settings = get_settings()
    root = database_scope(settings.project_root)
    chars_prefix = database_scope(settings.characters_dir).rstrip(os.sep) + os.sep
    is_dict = isinstance(target, dict)
    for key in ("gpt_weights_path", "sovits_weights_path", "ref_audio_path", "refer_audio_path"):
        raw = str((target.get(key) if is_dict else getattr(target, key, None)) or "").strip().strip("\"'")
        if raw:
            p = Path(raw) if Path(raw).is_absolute() else Path(root) / raw.replace("\\", "/")
            scoped = database_scope(p)
            if scoped.startswith(chars_prefix) and not Path(scoped).is_file():
                name = str((target.get("name") if is_dict else getattr(target, "name", None)) or "").strip() or "当前角色"
                return (
                    f"找不到角色「{name}」的语音文件：程序文件夹里的 characters 文件夹中没有它了。"
                    "如果是从旧版升级，请把旧文件夹里的 characters 文件夹复制过来；"
                    "也可以到「设置中心 → 角色与会话」重新选择角色。"
                )
    return None
