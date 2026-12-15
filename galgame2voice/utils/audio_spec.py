"""Audio specification probing, LRU caching, and reference audio validation."""

from __future__ import annotations

import array
import asyncio
import re
import struct
import sys
import threading
import wave
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def project_file(path: str | Path) -> Path | None:
    """
    Existing file for a project-relative path. The configured install root (beside the
    portable exe, or GALGAME2VOICE_PROJECT_ROOT) comes first, then the source tree, so a
    frozen build or a relocated data root does not depend on the working directory.
    """
    roots: list[Path] = []
    try:
        from galgame2voice.config import get_settings

        roots.append(Path(get_settings().project_root))
    except Exception:
        pass
    roots.append(_PROJECT_ROOT)
    for root in roots:
        try:
            candidate = root / path
            if candidate.is_file():
                return candidate
        except (OSError, TypeError, ValueError):
            continue
    return None

REFERENCE_AUDIO_MIN_SECONDS: float = 3.0
REFERENCE_AUDIO_MAX_SECONDS: float = 10.0
WAV_HEADER_BYTES: int = 44
PCM_32KHZ_16BIT_MONO_BYTE_RATE: float = 64000.0


def _safe_resolve_path(path_val: str | Path) -> Path:
    """Safely resolves path, falling back to absolute() on Windows permission errors."""
    p = Path(path_val)
    try:
        return p.resolve()
    except (OSError, PermissionError):
        return p.absolute()


@dataclass(frozen=True)
class AudioSpec:
    """Audio specification containing duration in seconds, sample rate, and channel count."""

    duration_s: float
    sample_rate: int = 0
    channels: int = 1


from galgame2voice.utils.audio_probing import (  # noqa: E402, F401
    _MP3_MAX_PROBE_BYTES, _mp3_frame, _mp3_vbr_header_samples, _parse_wav_chunks,
    _probe_flac_streaminfo, _probe_from_bytes, _probe_mp3_frames, _probe_ogg_granule,
    _probe_soundfile, _probe_wav_riff_header, _spec_from_wave, _parse_wav_chunk_views, _spec_from_wave_within,
)


class AudioSpecCache:
    """
    In-memory LRU cache for audio file specifications (duration, sample rate, channels).
    Keyed by (resolved_path, mtime_ns, size) so modifications on disk automatically invalidate stale specs.
    """

    def __init__(self, maxsize: int = 512) -> None:
        self._maxsize = maxsize
        self._cache: OrderedDict[tuple[str, int, int], AudioSpec] = OrderedDict()
        self._lock = threading.Lock()

    def get_spec(self, path: str | Path | bytes | bytearray | memoryview) -> AudioSpec | None:
        if isinstance(path, (bytes, bytearray, memoryview)):
            return _probe_from_bytes(bytes(path))
        try:
            p = Path(path)
            if not p.is_file():
                p = project_file(path) or p
            if not p.is_file():
                return None
            st = p.stat()
            key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
            with self._lock:
                if key in self._cache:
                    self._cache.move_to_end(key)
                    return self._cache[key]
        except (OSError, TypeError, ValueError):
            return None

        spec = self._probe(p)
        if spec is not None:
            with self._lock:
                self._cache[key] = spec
                self._cache.move_to_end(key)
                while len(self._cache) > self._maxsize:
                    self._cache.popitem(last=False)
        return spec

    def get_duration(self, path: str | Path | bytes | bytearray | memoryview) -> float | None:
        spec = self.get_spec(path)
        return spec.duration_s if spec else None

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    @staticmethod
    def _probe(p: Path) -> AudioSpec | None:
        # 1. Try soundfile first
        spec = _probe_soundfile(str(p))
        if spec is not None:
            return spec

        suffix = p.suffix.lower()
        if suffix == ".wav":
            try:
                with p.open("rb") as f, wave.open(f, "rb") as w:
                    spec = _spec_from_wave_within(w, p.stat().st_size - f.tell())
                    if spec is not None:
                        return spec
            except (wave.Error, EOFError, struct.error, OSError):
                pass

        if suffix in (".flac", ".mp3"):
            try:
                with p.open("rb") as f:
                    if suffix == ".flac":
                        spec = _probe_flac_streaminfo(f.read(42))
                    else:
                        data = f.read(_MP3_MAX_PROBE_BYTES + 1)
                        spec = _probe_mp3_frames(data) if len(data) <= _MP3_MAX_PROBE_BYTES else None
                if spec is not None:
                    return spec
            except OSError:
                pass

        if suffix in (".ogg", ".opus"):
            try:
                data = p.read_bytes()
                spec = _probe_ogg_granule(data, suffix=suffix)
                if spec is not None:
                    return spec
            except (OSError, ValueError, TypeError, IndexError):
                pass

        # Fallback: read bytes and attempt raw header probing
        try:
            data = p.read_bytes()
            return _probe_from_bytes(data)
        except (OSError, ValueError, TypeError, IndexError):
            pass

        return None


_AUDIO_SPEC_CACHE = AudioSpecCache()
_GLOBAL_AUDIO_SPEC_CACHE = _AUDIO_SPEC_CACHE


def probe_audio_spec(
    path_or_bytes: str | Path | bytes | bytearray | memoryview | None,
) -> AudioSpec | None:
    """
    Probes full audio specification (duration_s, sample_rate, channels).
    Accepts a file path (str or Path) or raw audio bytes/bytearray/memoryview.
    Uses LRU cache for file paths; executes byte reading and raw WAV RIFF header parsing fallback for bytes.
    """
    if path_or_bytes is None:
        return None
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        return _probe_from_bytes(bytes(path_or_bytes))
    return _AUDIO_SPEC_CACHE.get_spec(path_or_bytes)


def probe_audio_duration_seconds(
    path_or_bytes: str | Path | bytes | bytearray | memoryview | None,
) -> float | None:
    """
    Returns audio duration in seconds for WAV, OGG, Opus, etc., or None if
    the duration cannot be determined. Uses AudioSpecCache for file paths.
    """
    if not path_or_bytes:
        return None
    spec = probe_audio_spec(path_or_bytes)
    return spec.duration_s if spec else None


async def async_probe_audio_duration_seconds(
    path_or_bytes: str | Path | bytes | bytearray | memoryview | None,
) -> float | None:
    """
    Asynchronously probes audio duration in seconds.
    File metadata and decoding run in a worker thread, using the shared stat
    cache (mtime_ns, size). Byte buffers need no filesystem access.
    """
    if not path_or_bytes:
        return None
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        return probe_audio_duration_seconds(path_or_bytes)

    # The synchronous probe already consults the stat cache; offload both
    # filesystem metadata and decoding so slow disks cannot stall streams.
    return await asyncio.to_thread(probe_audio_duration_seconds, path_or_bytes)


def _locate_reference_file(path: str | Path) -> Path | None:
    """
    Locates existing reference audio file. Prioritizes project_file() over current
    working directory for relative paths to avoid dependency on process workdir,
    and falls back to a moved GPT-SoVITS engine folder for missing engine clips.
    """
    p = Path(path)
    if p.is_absolute():
        found = p if p.is_file() else None
    else:
        found = project_file(p) or (p if p.is_file() else None)
    if found is not None:
        return found
    from galgame2voice.utils.path_guard import find_moved_engine_file

    return find_moved_engine_file(path)


def validate_reference_audio(
    path_or_bytes: str | Path | bytes | bytearray | memoryview | None,
) -> tuple[bool, str]:
    """
    Checks reference audio (file path or raw bytes) against GPT-SoVITS's 3~10s hard constraint.
    Returns (True, "") on success, or (False, error_message) on violation.
    """
    if path_or_bytes is None:
        return False, "empty reference audio path"

    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        if len(path_or_bytes) == 0:
            return False, "empty reference audio data"
        spec = probe_audio_spec(path_or_bytes)
        if spec is None:
            # Undeterminable (exotic container) — let the engine decide rather than block.
            return True, ""
        if not (REFERENCE_AUDIO_MIN_SECONDS <= spec.duration_s <= REFERENCE_AUDIO_MAX_SECONDS):
            return False, (
                f"reference audio duration {spec.duration_s:.2f}s is outside the "
                f"{REFERENCE_AUDIO_MIN_SECONDS:.0f}~{REFERENCE_AUDIO_MAX_SECONDS:.0f}s range"
            )
        return True, ""

    ref_audio_str = str(path_or_bytes)
    if not ref_audio_str.strip():
        return False, "empty reference audio path"

    found = _locate_reference_file(path_or_bytes)
    if found is None:
        return False, f"reference audio file not found: {ref_audio_str}"
    p = found.resolve()

    duration = probe_audio_duration_seconds(str(p))
    if duration is None:
        # Undeterminable (exotic container) — let the engine decide rather than block.
        return True, ""
    if not (REFERENCE_AUDIO_MIN_SECONDS <= duration <= REFERENCE_AUDIO_MAX_SECONDS):
        return False, (
            f"reference audio duration {duration:.2f}s is outside the "
            f"{REFERENCE_AUDIO_MIN_SECONDS:.0f}~{REFERENCE_AUDIO_MAX_SECONDS:.0f}s range: {ref_audio_str}"
        )
    return True, ""


def resolve_reference_audio_path(path: str) -> str:
    """Converts a relative project reference audio path to an absolute path for GPT-SoVITS."""
    if not path:
        return ""
    found = _locate_reference_file(path)
    return str(found.resolve()) if found else path


def extract_wav_duration(audio: bytes) -> float | None:
    """
    Extracts exact audio duration in seconds from RIFF/WAVE header and fmt chunk byte_rate,
    falling back to 32kHz 16-bit mono PCM estimation.
    """
    if not audio or len(audio) <= WAV_HEADER_BYTES:
        return None
    try:
        fmt, data_len, _ = _parse_wav_chunks(audio)
        if fmt and len(fmt) >= 16:
            _byte_rate = struct.unpack_from("<I", fmt, 8)[0]
            if _byte_rate > 0:
                effective_data_len = data_len if data_len is not None else max(0, len(audio) - WAV_HEADER_BYTES)
                return max(0.05, effective_data_len / float(_byte_rate))
    except (struct.error, IndexError, TypeError, ZeroDivisionError):
        pass
    # Fallback: assume 32000Hz 16-bit mono PCM (64000 bytes/sec)
    return max(0.05, (len(audio) - WAV_HEADER_BYTES) / PCM_32KHZ_16BIT_MONO_BYTE_RATE)


# ============================================================================
# Silent Audio Invariant: an all-zero WAV is a FAILED synthesis, not a success
# ============================================================================

SILENT_AUDIO_ERROR = (
    "TTS synthesis produced all-zero silent audio. This almost always means the GPU's "
    "half-precision (FP16) inference is defective (e.g. NVIDIA MX450 / GTX 16-series / TU117): "
    "the vocoder overflowed to NaN and was clamped to silence. "
    "Fix: restart the GPT-SoVITS engine with FP32 single precision (is_half=False). The launcher's "
    "automatic FP16/FP32 probe runs ONLY when precision has no other source (a 启动.bat precision flag, "
    "GPT_SOVITS_PRECISION/GPT_SOVITS_DEVICE, the console setting, or a verified data/precision.json "
    "entry), so a plain re-run of 启动.bat keeps FP16 whenever one of those already pinned it: delete "
    "data/precision.json (or switch precision in the web console, which rewrites it) and then re-run "
    "启动.bat. "
    "On Linux/container export is_half=false (or GPT_SOVITS_PRECISION=fp32, which the launcher applies "
    "directly without probing) before starting api_v2.py. See logs/gpt_sovits.log."
)

SILENT_AUDIO_USER_GUIDANCE_MANAGED = (
    "语音合成输出了静音（常见于显卡 FP16 半精度兼容问题）。"
    "请在「设置中心 → 语音服务」将「计算方式」改为「FP32 单精度 · 兼容模式」，"
    "再到「运行状态」重启语音引擎后重试。"
)

SILENT_AUDIO_USER_GUIDANCE_EXTERNAL = (
    "语音合成输出了静音（常见于显卡 FP16 半精度兼容问题）。"
    "请使用 FP32 单精度（is_half=False）重新启动语音引擎后重试。"
)


def is_silent_audio_error(exc_or_msg: Exception | str | None) -> bool:
    """Returns True when an exception or message represents the silent-audio FP16 failure."""
    if exc_or_msg is None:
        return False
    text = str(exc_or_msg)
    return SILENT_AUDIO_ERROR in text or "all-zero silent audio" in text.lower()


def describe_silent_audio_error(
    exc_or_msg: Exception | str | None,
    *,
    managed_engine: bool | None = None,
    base_url: str | None = None,
    supervisor: Any = None,
) -> str | None:
    """Returns actionable Chinese FP32 guidance for UI surfaces when synthesis yielded all-zero audio."""
    if not is_silent_audio_error(exc_or_msg):
        return None
    if managed_engine is None:
        managed_engine = False
        try:
            from galgame2voice.services.engine_supervisor import get_engine_supervisor
            from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint

            effective_url = base_url
            if not effective_url:
                from galgame2voice.services.gpt_sovits_client import get_gpt_sovits_client

                effective_url = getattr(get_gpt_sovits_client(), "base_url", None)
            if effective_url:
                endpoint = parse_sovits_endpoint(effective_url, source="runtime")
                sup = supervisor if supervisor is not None else get_engine_supervisor()
                launch = sup.get_managed_launch(endpoint)
                managed_engine = bool(launch is not None and launch.process.poll() is None)
        except Exception:
            managed_engine = False
    return (
        SILENT_AUDIO_USER_GUIDANCE_MANAGED
        if managed_engine
        else SILENT_AUDIO_USER_GUIDANCE_EXTERNAL
    )


def wav_peak_amplitude(audio: bytes) -> float | None:
    """
    Returns the peak absolute sample value (normalized 0.0~1.0) of a RIFF/WAVE
    payload (PCM16 or float32), or None if the container/samples cannot be parsed.
    A zero-length data chunk counts as undeterminable (None), not silent.
    """
    try:
        if len(audio) < WAV_HEADER_BYTES:
            return None
        fmt, _, data = _parse_wav_chunks(audio, include_data_bytes=True)
        if not fmt or len(fmt) < 16 or not data:
            return None
        audio_format, _channels, _rate, _byte_rate, _align, bits = struct.unpack_from("<HHIIHH", fmt, 0)
        if audio_format == 0xFFFE and len(fmt) >= 26:  # WAVE_FORMAT_EXTENSIBLE
            audio_format = struct.unpack_from("<H", fmt, 24)[0]
        if audio_format == 1 and bits == 16:
            count = len(data) // 2
            if count == 0:
                return None
            samples = array.array("h")
            samples.frombytes(data[: count * 2])
            if sys.byteorder == "big":
                samples.byteswap()
            return max(abs(s) for s in samples) / 32768.0
        if audio_format == 3 and bits == 32:
            count = len(data) // 4
            if count == 0:
                return None
            float_samples = array.array("f")
            float_samples.frombytes(data[: count * 4])
            if sys.byteorder == "big":
                float_samples.byteswap()
            return max(abs(s) for s in float_samples)
        return None
    except Exception:
        return None


_NON_ZERO_BYTE_RE = re.compile(rb"[^\x00]")
_NON_FLOAT_ZERO_BYTE_RE = re.compile(rb"[^\x00\x80]")


def is_silent_audio(audio: bytes) -> bool:
    """True only when the WAV parses and every sample is exactly zero."""
    try:
        fmt, data = _parse_wav_chunk_views(audio)
        if fmt is None or len(fmt) < 16 or data is None or len(data) == 0:
            return False
        audio_format, _channels, _rate, _byte_rate, _align, bits = struct.unpack_from("<HHIIHH", fmt, 0)
        if audio_format == 0xFFFE and len(fmt) >= 26:  # WAVE_FORMAT_EXTENSIBLE
            audio_format = struct.unpack_from("<H", fmt, 24)[0]
        if audio_format == 1 and bits == 16:
            count = len(data) // 2
            if count == 0:
                return False
            return _NON_ZERO_BYTE_RE.search(data[: count * 2]) is None
        if audio_format == 3 and bits == 32:
            count = len(data) // 4
            if count == 0:
                return False
            f32_view = data[: count * 4]
            if _NON_FLOAT_ZERO_BYTE_RE.search(f32_view) is not None:
                return False
            if _NON_ZERO_BYTE_RE.search(f32_view) is None:
                return True
            return all(sample == 0.0 for (sample,) in struct.iter_unpack("<f", f32_view))
        return False
    except Exception:
        return False


# Backward compatibility alias
wav_is_silent = is_silent_audio


__all__ = [
    "AudioSpec",
    "AudioSpecCache",
    "_AUDIO_SPEC_CACHE",
    "_GLOBAL_AUDIO_SPEC_CACHE",
    "REFERENCE_AUDIO_MIN_SECONDS",
    "REFERENCE_AUDIO_MAX_SECONDS",
    "probe_audio_spec",
    "probe_audio_duration_seconds",
    "async_probe_audio_duration_seconds",
    "validate_reference_audio",
    "resolve_reference_audio_path",
    "extract_wav_duration",
    "SILENT_AUDIO_ERROR",
    "SILENT_AUDIO_USER_GUIDANCE_MANAGED",
    "SILENT_AUDIO_USER_GUIDANCE_EXTERNAL",
    "is_silent_audio_error",
    "describe_silent_audio_error",
    "wav_peak_amplitude",
    "is_silent_audio",
    "wav_is_silent",
]
