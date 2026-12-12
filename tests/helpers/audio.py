"""Shared synthetic PCM WAV builders for backend unit and integration tests."""

from __future__ import annotations

import io
from pathlib import Path
import struct
import wave
from typing import Optional, Union

PathLike = Union[str, Path]


def _build_square_wave_pcm(num_frames: int, amplitude: int, half_period: int) -> bytes:
    """Return 16-bit mono PCM bytes for a deterministic square wave."""
    if num_frames <= 0:
        return b""
    step = max(1, int(half_period))
    amp = max(-32767, min(32767, int(amplitude)))
    pos_sample = struct.pack("<h", amp)
    neg_sample = struct.pack("<h", -amp)
    full_cycle = pos_sample * step + neg_sample * step
    cycle_len = step * 2
    full_cycles, rem = divmod(num_frames, cycle_len)
    if rem == 0:
        return full_cycle * full_cycles
    tail_pos = min(rem, step)
    tail_neg = max(0, rem - step)
    return full_cycle * full_cycles + pos_sample * tail_pos + neg_sample * tail_neg


def make_test_wav_bytes(
    *,
    duration_sec: float = 1.0,
    sample_rate: int = 16000,
    channels: int = 1,
    sampwidth: int = 2,
    amplitude: int = 0,
    frame: Optional[bytes] = None,
    num_frames: Optional[int] = None,
    waveform: str = "constant",
    half_period: int = 100,
) -> bytes:
    """Build an in-memory PCM WAV payload for tests.

    Args:
        duration_sec: Audio duration in seconds (ignored when ``num_frames`` is given).
        sample_rate: Sample rate in Hz.
        channels: Number of audio channels (default 1 / mono).
        sampwidth: Sample width in bytes (default 2 / 16-bit PCM).
        amplitude: Signed sample amplitude when ``frame`` is not supplied.
        frame: Explicit raw frame bytes repeated ``frames`` times (overrides ``amplitude``/``waveform``).
        num_frames: Exact number of frames to emit; defaults to ``int(sample_rate * duration_sec)``.
        waveform: ``"constant"`` (default, flat sample value ``amplitude``) or ``"square"``
            (alternating ``+amplitude`` / ``-amplitude`` every ``half_period`` frames for audible tests).
        half_period: Half-period in frames when ``waveform="square"``.
    """
    frames = int(sample_rate * duration_sec) if num_frames is None else int(num_frames)
    if frames < 0:
        raise ValueError("num_frames/duration_sec must be non-negative")

    if frame is not None:
        pcm = frame * frames
    elif waveform == "square":
        if sampwidth != 2:
            raise ValueError("waveform='square' requires sampwidth=2")
        mono_pcm = _build_square_wave_pcm(frames, amplitude, half_period)
        if channels == 1:
            pcm = mono_pcm
        else:
            pcm = b"".join(mono_pcm[i : i + 2] * channels for i in range(0, len(mono_pcm), 2))
    elif waveform == "constant":
        if sampwidth == 1:
            sample = bytes([max(0, min(255, int(amplitude) + 128))])
        else:
            sample = int(amplitude).to_bytes(sampwidth, "little", signed=True)
        pcm = sample * (frames * channels)
    else:
        raise ValueError(f"Unsupported waveform: {waveform!r}")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def write_test_wav(
    path: PathLike,
    *,
    duration_sec: float = 1.0,
    sample_rate: int = 16000,
    channels: int = 1,
    sampwidth: int = 2,
    amplitude: int = 0,
    frame: Optional[bytes] = None,
    num_frames: Optional[int] = None,
    waveform: str = "constant",
    half_period: int = 100,
) -> Path:
    """Write a synthetic PCM WAV file to ``path`` (creating parent dirs) and return ``Path(path)``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(
        make_test_wav_bytes(
            duration_sec=duration_sec,
            sample_rate=sample_rate,
            channels=channels,
            sampwidth=sampwidth,
            amplitude=amplitude,
            frame=frame,
            num_frames=num_frames,
            waveform=waveform,
            half_period=half_period,
        )
    )
    return target
