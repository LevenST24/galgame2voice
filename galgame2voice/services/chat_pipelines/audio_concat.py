"""Master WAV concatenation pipeline helper for streaming chat replies."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
import uuid

from galgame2voice.utils.audio_concat import concat_wav_files as _util_concat_wav_files

from .stream_persist_policy import plan_master_audio_url

logger = logging.getLogger("galgame2voice.services.chat_pipelines.audio_concat")


def concat_wav_files(
    chunk_paths: list[str | Path],
    output_path: str | Path,
    pause_duration: float = 0.0,
) -> bool:
    """Concatenates WAV chunk files into a single output WAV file."""
    return _util_concat_wav_files(chunk_paths, output_path, pause_duration)


_concat_wav = concat_wav_files


async def concat_audio_chunks(
    audio_chunks: Sequence[Mapping[str, Any]],
    *,
    audio_dir: Path,
    concat_fn: Callable[..., bool] | None = None,
    pause_duration: float = 0.0,
) -> str:
    """Concatenates multi-chunk reply audio into a master WAV in a worker thread.

    Returns ``""`` for empty chunks, the single chunk's URL for a single chunk,
    the generated ``/audio/full_<hex>.wav`` URL on success, or falls back to
    the first chunk's URL if concatenation fails or raises.
    """
    plan = plan_master_audio_url(audio_chunks)
    if not plan["needs_concat"]:
        return str(plan["audio_url"])

    fn = concat_fn if concat_fn is not None else concat_wav_files
    try:
        full_filename = f"full_{uuid.uuid4().hex[:12]}.wav"
        full_path = Path(audio_dir) / full_filename
        ok = await asyncio.to_thread(
            fn,
            plan["chunk_paths"],
            full_path,
            pause_duration,
        )
        return f"/audio/{full_filename}" if ok else str(plan["fallback_audio_url"])
    except Exception as cat_err:
        logger.warning("Failed to concatenate audio chunks: %s", cat_err)
        return str(plan["fallback_audio_url"])


__all__ = [
    "concat_wav_files",
    "_concat_wav",
    "concat_audio_chunks",
]
