"""
Audio specification probing, LRU caching, and reference audio validation for galgame2voice.

Provides:
- AudioSpec dataclass (duration_s, sample_rate, channels)
- AudioSpecCache LRU cache keyed by (resolved_path, mtime_ns, size)
- Singleton _AUDIO_SPEC_CACHE (and _GLOBAL_AUDIO_SPEC_CACHE alias)
- probe_audio_spec(path_or_bytes) with soundfile/wave and raw WAV RIFF, FLAC and MP3 header fallbacks
- probe_audio_duration_seconds(path_or_bytes)
- async_probe_audio_duration_seconds(path_or_bytes)
- validate_reference_audio(path_or_bytes) enforcing the 3.0s ~ 10.0s hard constraint
- extract_wav_duration(audio: bytes)
- resolve_reference_audio_path(path: str)
- SILENT_AUDIO_ERROR message for FP16 clamping / all-zero audio
- wav_peak_amplitude(audio: bytes)
- is_silent_audio(audio: bytes) and wav_is_silent alias
"""

from __future__ import annotations

import array
import asyncio
import io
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


def _parse_wav_chunks(
    data: bytes,
    include_data_bytes: bool = False,
) -> tuple[bytes | None, int | None, bytes | None]:
    """Scans RIFF/WAVE chunks and returns (fmt_bytes, data_len, data_bytes)."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None, None, None
    try:
        pos = 12
        fmt: bytes | None = None
        data_len: int | None = None
        data_bytes: bytes | None = None
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = int.from_bytes(data[pos + 4 : pos + 8], "little")
            if chunk_id == b"fmt ":
                fmt = data[pos + 8 : pos + 8 + chunk_size]
            elif chunk_id == b"data":
                # A streaming encoder leaves the size as 0xFFFFFFFF: count only what is there.
                data_len = min(chunk_size, max(0, len(data) - pos - 8))
                if include_data_bytes:
                    data_bytes = data[pos + 8 : pos + 8 + chunk_size]
                break
            pos += 8 + chunk_size + (chunk_size & 1)
        return fmt, data_len, data_bytes
    except (IndexError, TypeError, ValueError):
        return None, None, None


def _probe_wav_riff_header(data: bytes) -> AudioSpec | None:
    """
    Parses raw WAV RIFF header and fmt chunk to determine sample rate, channels,
    and duration without requiring third-party libraries.
    """
    fmt, data_len, _ = _parse_wav_chunks(data)
    if fmt and len(fmt) >= 16:
        try:
            channels = struct.unpack_from("<H", fmt, 2)[0]
            sample_rate = struct.unpack_from("<I", fmt, 4)[0]
            byte_rate = struct.unpack_from("<I", fmt, 8)[0]
            effective_data_len = data_len if data_len is not None else max(0, len(data) - WAV_HEADER_BYTES)
            if byte_rate > 0:
                duration_s = max(0.05, effective_data_len / float(byte_rate))
            elif sample_rate > 0 and channels > 0:
                duration_s = max(0.05, effective_data_len / float(sample_rate * channels * 2))
            else:
                duration_s = max(0.05, (len(data) - WAV_HEADER_BYTES) / PCM_32KHZ_16BIT_MONO_BYTE_RATE)
            return AudioSpec(
                duration_s=duration_s,
                sample_rate=sample_rate if sample_rate > 0 else 32000,
                channels=channels if channels > 0 else 1,
            )
        except (struct.error, IndexError, TypeError, ZeroDivisionError):
            pass
    return None


def _probe_ogg_granule(data: bytes, suffix: str = ".ogg") -> AudioSpec | None:
    """Parses OggS container granules to estimate duration and sample rate."""
    idx = data.rfind(b"OggS")
    if idx >= 0 and idx + 14 <= len(data):
        try:
            granule = int.from_bytes(data[idx + 6 : idx + 14], "little")
            if granule > 0:
                rate = 48000 if suffix == ".opus" or b"OpusHead" in data[:64] else 0
                if rate == 0:
                    h = data.find(b"\x01vorbis")
                    if h > 0:
                        rate = int.from_bytes(data[h + 12 : h + 16], "little")
                if rate > 0:
                    return AudioSpec(
                        duration_s=granule / rate,
                        sample_rate=rate,
                        channels=1,
                    )
        except (IndexError, TypeError, ValueError, ZeroDivisionError):
            pass
    return None


def _probe_flac_streaminfo(header: bytes) -> AudioSpec | None:
    """Reads a FLAC file's length from STREAMINFO, the metadata block that must come first."""
    if len(header) < 42 or header[:4] != b"fLaC" or header[4] & 0x7F != 0:
        return None
    info = int.from_bytes(header[18:26], "big")
    rate = info >> 44
    channels = ((info >> 41) & 0x7) + 1
    total_samples = info & 0xFFFFFFFFF
    if rate <= 0 or total_samples <= 0:  # 0 samples means the encoder did not know
        return None
    return AudioSpec(duration_s=total_samples / rate, sample_rate=rate, channels=channels)


_MP3_SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
_MP3_KBPS_MPEG1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MP3_KBPS_MPEG2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_MP3_MAX_PROBE_BYTES = 64 * 1024 * 1024
_MP3_TRAILING_TAGS = (b"TAG", b"APETAGEX", b"LYRICS", b"ID3")


def _mp3_frame(data: bytes, pos: int) -> tuple[int, int, int, int] | None:
    """(frame_bytes, samples, sample_rate, channels) of an MPEG Layer III frame header at pos."""
    if pos + 4 > len(data):
        return None
    h = int.from_bytes(data[pos : pos + 4], "big")
    version = (h >> 19) & 3
    bitrate_index = (h >> 12) & 15
    rate_index = (h >> 10) & 3
    if h >> 21 != 0x7FF or (h >> 17) & 3 != 1 or version == 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    rate = _MP3_SAMPLE_RATES[version][rate_index]
    samples = 1152 if version == 3 else 576
    kbps = (_MP3_KBPS_MPEG1 if version == 3 else _MP3_KBPS_MPEG2)[bitrate_index]
    size = samples // 8 * kbps * 1000 // rate + ((h >> 9) & 1)
    return size, samples, rate, 1 if (h >> 6) & 3 == 3 else 2


def _mp3_vbr_header_samples(data: bytes, pos: int, mpeg1: bool, channels: int, samples: int) -> int | None:
    """Sample count from a Xing/Info or VBRI header in the first frame, encoder delay removed."""
    side_info = (32 if channels == 2 else 17) if mpeg1 else (17 if channels == 2 else 9)
    xing = pos + 4 + side_info
    if data[xing : xing + 4] in (b"Xing", b"Info"):
        flags = int.from_bytes(data[xing + 4 : xing + 8], "big")
        if not flags & 1:
            return None
        total = int.from_bytes(data[xing + 8 : xing + 12], "big") * samples
        lame = xing + 8 + 4 * bool(flags & 1) + 4 * bool(flags & 2) + 100 * bool(flags & 4) + 4 * bool(flags & 8)
        if data[lame : lame + 4] in (b"LAME", b"Lavf", b"Lavc") and lame + 24 <= len(data):
            delay_padding = int.from_bytes(data[lame + 21 : lame + 24], "big")
            total -= (delay_padding >> 12) + (delay_padding & 0xFFF)
        return total if total > 0 else None
    vbri = pos + 4 + 32
    if data[vbri : vbri + 4] == b"VBRI":
        total = int.from_bytes(data[vbri + 14 : vbri + 18], "big") * samples
        return total if total > 0 else None
    return None


def _probe_mp3_frames(data: bytes) -> AudioSpec | None:
    """
    Reads an MP3's length from a Xing/Info/VBRI header, or by walking its Layer III frames.
    Gives up (None) when the stream does not parse cleanly to the end.
    """
    pos = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        size = 0
        for b in data[6:10]:
            size = (size << 7) | (b & 0x7F)
        pos = 10 + size + (10 if data[5] & 0x10 else 0)
    # Skip leading padding to the first frame that is followed by another frame.
    limit = min(len(data), pos + 64 * 1024)
    while pos < limit:
        first = _mp3_frame(data, pos)
        if first is not None and (pos + first[0] >= len(data) or _mp3_frame(data, pos + first[0]) is not None):
            break
        pos += 1
    else:
        return None
    _, samples, rate, channels = first
    vbr_samples = _mp3_vbr_header_samples(data, pos, samples == 1152, channels, samples)
    if vbr_samples is not None:
        return AudioSpec(duration_s=vbr_samples / rate, sample_rate=rate, channels=channels)

    total = 0
    while True:
        frame = _mp3_frame(data, pos)
        if frame is None or frame[2] != rate:
            break
        if pos + frame[0] > len(data):  # last frame cut short
            pos = len(data)
            break
        total += frame[1]
        pos += frame[0]
    rest = data[pos:]
    if len(rest) >= 4 and not rest.startswith(_MP3_TRAILING_TAGS) and rest.strip(b"\x00"):
        return None  # stopped in the middle of the stream: unsure how long it is
    return AudioSpec(duration_s=total / rate, sample_rate=rate, channels=channels) if total else None


def _spec_from_wave(w: Any) -> AudioSpec | None:
    """Constructs AudioSpec from an opened stdlib wave reader."""
    framerate = w.getframerate()
    channels = w.getnchannels()
    nframes = w.getnframes()
    if framerate > 0:
        return AudioSpec(
            duration_s=nframes / framerate,
            sample_rate=framerate,
            channels=channels,
        )
    return None


def _spec_from_wave_within(w: Any, data_bytes: int) -> AudioSpec | None:
    """Like _spec_from_wave, but counts only the frames the file holds after the data header.

    ffmpeg writing to a pipe leaves the RIFF and data sizes as 0xFFFFFFFF; libsndfile then reads
    to the end of the file, so do the same instead of reporting hours.
    """
    spec = _spec_from_wave(w)
    block = w.getsampwidth() * w.getnchannels()
    if spec is None or block <= 0 or w.getnframes() * block <= data_bytes:
        return spec
    frames = max(0, data_bytes) // block
    return AudioSpec(duration_s=frames / spec.sample_rate, sample_rate=spec.sample_rate, channels=spec.channels)


def _probe_soundfile(source: Any) -> AudioSpec | None:
    """Probes AudioSpec from path string or file-like buffer using soundfile."""
    try:
        import soundfile as sf

        info = sf.info(source)
        return AudioSpec(
            duration_s=float(info.duration),
            sample_rate=int(info.samplerate),
            channels=int(info.channels),
        )
    except (RuntimeError, ValueError, TypeError, OSError, ImportError):
        return None


def _probe_from_bytes(data: bytes) -> AudioSpec | None:
    """Probes AudioSpec from in-memory byte buffer using soundfile, wave, and fallback parsers."""
    if not data or len(data) < 12:
        return None

    # 1. Try soundfile
    spec = _probe_soundfile(io.BytesIO(data))
    if spec is not None:
        return spec

    # 2. Try stdlib wave
    try:
        buf = io.BytesIO(data)
        with wave.open(buf, "rb") as w:
            spec = _spec_from_wave_within(w, len(data) - buf.tell())
            if spec is not None:
                return spec
    except (wave.Error, EOFError, struct.error, OSError):
        pass

    # 3. Raw WAV RIFF header parsing fallback
    spec = _probe_wav_riff_header(data)
    if spec is not None:
        return spec

    # 4. Raw OGG / Opus granule parsing fallback
    spec = _probe_ogg_granule(data)
    if spec is not None:
        return spec

    return None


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


def _parse_wav_chunk_views(
    audio: bytes,
) -> tuple[memoryview | None, memoryview | None]:
    """Zero-copy scan of RIFF/WAVE chunks returning (fmt_view, data_view)."""
    if len(audio) < WAV_HEADER_BYTES or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return None, None
    mv = memoryview(audio)
    pos = 12
    fmt_view: memoryview | None = None
    data_view: memoryview | None = None
    total = len(audio)
    while pos + 8 <= total:
        chunk_id = audio[pos : pos + 4]
        chunk_size = int.from_bytes(audio[pos + 4 : pos + 8], "little")
        chunk_start = pos + 8
        chunk_end = chunk_start + chunk_size
        if chunk_id == b"fmt ":
            fmt_view = mv[chunk_start:chunk_end]
        elif chunk_id == b"data":
            data_view = mv[chunk_start:chunk_end]
            break
        pos = chunk_end + (chunk_size & 1)
    return fmt_view, data_view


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


# ============================================================================
# Cut-off speech: now and then the engine ends a line after its first syllables
# ============================================================================

# Seconds of speech per written character at speed 1. The fastest complete line out of 400 (four
# voices on GPT-SoVITS v2ProPlus) took 0.138; lines that ended after a syllable or two took under 0.1.
MIN_SPEECH_SECONDS_PER_CHAR = 0.12

_SPOKEN_CHAR_RE = re.compile(r"[\u3005\u3041-\u3096\u30a1-\u30fa\u30fc\u3400-\u4dbf\u4e00-\u9fff0-9\uff10-\uff19]")


def speech_is_cut_off(audio: bytes, text: str, *, speed_factor: float = 1.0, trailing_pause: float = 0.0) -> bool:
    """True when the audio is too short to hold every character of ``text``."""
    duration = extract_wav_duration(audio)
    if duration is None:
        return False
    spoken_chars = len(_SPOKEN_CHAR_RE.findall(text))
    return (duration - trailing_pause) * speed_factor < spoken_chars * MIN_SPEECH_SECONDS_PER_CHAR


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
    "speech_is_cut_off",
]
