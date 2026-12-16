"""
Audio concatenation utilities for multi-chunk WAV synthesis.
Provides micro-fade boundary smoothing and configurable pause duration insertion.
"""

from __future__ import annotations

import array
import logging
from pathlib import Path
import wave

logger = logging.getLogger(__name__)


def _collect_valid_chunks(
    chunk_paths: list[str | Path],
) -> tuple[list[Path], wave._wave_params | None]:
    """Filters chunk paths to existing readable WAV files matching the base format."""
    valid_files: list[Path] = []
    base_params = None

    for local_p in chunk_paths:
        if not local_p:
            continue
        p = Path(local_p)
        if not p.is_file():
            continue
        try:
            with wave.open(str(p), "rb") as w:
                cur_params = w.getparams()
                if base_params is None:
                    base_params = cur_params
                    valid_files.append(p)
                elif (
                    w.getnchannels() == base_params.nchannels
                    and w.getsampwidth() == base_params.sampwidth
                    and w.getframerate() == base_params.framerate
                ):
                    valid_files.append(p)
                else:
                    logger.warning(
                        "Skipping WAV chunk %s: mismatched audio parameters (channels=%d, sampwidth=%d, framerate=%d vs base channels=%d, sampwidth=%d, framerate=%d)",
                        p,
                        w.getnchannels(),
                        w.getsampwidth(),
                        w.getframerate(),
                        base_params.nchannels,
                        base_params.sampwidth,
                        base_params.framerate,
                    )
        except Exception as exc:
            logger.debug("Skipping unreadable WAV chunk %s: %s", p, exc)

    return valid_files, base_params


def _apply_micro_fade(raw_frames: bytes, base_params: wave._wave_params) -> bytes:
    """Applies micro-fade smoothing to 16-bit PCM chunk boundaries to eliminate pop/click artifacts."""
    n_ch = base_params.nchannels
    frame_bytes = 2 * n_ch
    if base_params.sampwidth != 2 or len(raw_frames) % frame_bytes != 0:
        return raw_frames

    total_frames = len(raw_frames) // frame_bytes
    fade_frames = min(int(base_params.framerate * 0.005), total_frames // 4)
    if fade_frames <= 0:
        return raw_frames

    fade_bytes = fade_frames * frame_bytes
    mv = memoryview(raw_frames)
    head = array.array("h")
    head.frombytes(mv[:fade_bytes])
    tail = array.array("h")
    tail.frombytes(mv[len(raw_frames) - fade_bytes :])

    for i in range(fade_frames):
        factor = i / fade_frames
        head_base = i * n_ch
        tail_base = (fade_frames - 1 - i) * n_ch
        for c in range(n_ch):
            head[head_base + c] = int(head[head_base + c] * factor)
            tail[tail_base + c] = int(tail[tail_base + c] * factor)

    return b"".join((head.tobytes(), mv[fade_bytes : len(raw_frames) - fade_bytes], tail.tobytes()))


def _build_silence_bytes(base_params: wave._wave_params, pause_duration: float) -> bytes:
    """Calculates silence byte padding for pause duration between chunks."""
    silence_frames_count = int(base_params.framerate * pause_duration)
    if silence_frames_count <= 0:
        return b""
    sample_silence = b"\x80" if base_params.sampwidth == 1 else b"\x00"
    return (sample_silence * base_params.sampwidth * base_params.nchannels) * silence_frames_count


def concat_wav_files(
    chunk_paths: list[str | Path],
    output_path: str | Path,
    pause_duration: float = 0.0,
) -> bool:
    """
    Synchronously concatenates a sequence of WAV chunks into a single WAV file.

    Validates audio format parameters (channels, sample width, framerate) across all chunks,
    applies micro-fade smoothing to 16-bit PCM chunk boundaries to avoid pop/click artifacts,
    and injects silence frames corresponding to `pause_duration` between chunks.

    Should be executed off the main event loop via `asyncio.to_thread()`.
    """
    if not chunk_paths:
        return False

    out_p = Path(output_path)
    base_params: wave._wave_params | None = None
    w_out: wave.Wave_write | None = None
    silence_bytes: bytes = b""
    valid_chunks_seen = 0

    def _close_and_cleanup() -> None:
        nonlocal w_out
        if w_out is not None:
            try:
                w_out.close()
            except Exception:
                pass
            w_out = None
        try:
            if out_p.exists():
                out_p.unlink(missing_ok=True)
        except OSError:
            pass

    try:
        for local_p in chunk_paths:
            if not local_p:
                continue
            p = Path(local_p)
            if not p.is_file():
                continue
            try:
                with wave.open(str(p), "rb") as w_in:
                    cur_params = w_in.getparams()
                    if base_params is not None and (
                        cur_params.nchannels != base_params.nchannels
                        or cur_params.sampwidth != base_params.sampwidth
                        or cur_params.framerate != base_params.framerate
                    ):
                        logger.warning(
                            "Skipping WAV chunk %s: mismatched audio parameters (channels=%d, sampwidth=%d, framerate=%d vs base channels=%d, sampwidth=%d, framerate=%d)",
                            p,
                            cur_params.nchannels,
                            cur_params.sampwidth,
                            cur_params.framerate,
                            base_params.nchannels,
                            base_params.sampwidth,
                            base_params.framerate,
                        )
                        continue
                    n_frames = w_in.getnframes()
                    raw_frames = w_in.readframes(n_frames)
            except Exception as exc:
                logger.debug("Skipping unreadable WAV chunk %s: %s", p, exc)
                continue

            if base_params is None:
                base_params = cur_params
                out_p.parent.mkdir(parents=True, exist_ok=True)
                w_out = wave.open(str(out_p), "wb")
                w_out.setparams(base_params)
                if pause_duration > 0:
                    silence_bytes = _build_silence_bytes(base_params, pause_duration)

            assert w_out is not None
            if pause_duration > 0 and valid_chunks_seen > 0 and silence_bytes:
                w_out.writeframes(silence_bytes)
            valid_chunks_seen += 1

            if not raw_frames:
                continue
            w_out.writeframes(_apply_micro_fade(raw_frames, base_params))

        if w_out is None:
            return False
        w_out.close()
        w_out = None
        return True
    except Exception as exc:
        logger.error("Failed to write concatenated WAV to %s: %s", out_p, exc)
        _close_and_cleanup()
        return False
    except BaseException:
        _close_and_cleanup()
        raise
