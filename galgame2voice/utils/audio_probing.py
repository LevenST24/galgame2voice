"""Binary container header probing helpers for audio_spec."""

from __future__ import annotations

import io
import struct
import wave
from dataclasses import dataclass
from typing import Any

WAV_HEADER_BYTES: int = 44
PCM_32KHZ_16BIT_MONO_BYTE_RATE: float = 64000.0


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


def _parse_wav_chunk_views(audio: bytes) -> tuple[memoryview | None, memoryview | None]:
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
