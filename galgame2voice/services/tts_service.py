"""
TTS Service and High-Level Audio Generation for galgame2voice.
Integrates the shared GPT-SoVITS singleton client with local audio storage,
sentence streaming, and the persistent TTS cache.
"""

import asyncio
import logging
import time
import uuid
from contextlib import aclosing
from pathlib import Path
from typing import Any, AsyncGenerator

from galgame2voice.config import get_settings
from galgame2voice.utils.path_guard import resolve_existing_audio_path
from galgame2voice.utils.audio_spec import _AUDIO_SPEC_CACHE
from galgame2voice.services.gpt_sovits_client import (
    GptSovitsClient,
    get_gpt_sovits_client,
    clean_japanese_parentheses,
    normalize_japanese_for_tts,
    resolve_tts_options,
    TTS_PRESETS,
    DYNAMIC_SPEED_MIN,
    DYNAMIC_SPEED_MAX,
    DYNAMIC_TEMP_MIN,
    DYNAMIC_TEMP_MAX,
)
from galgame2voice.utils.prosody import (
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
    clamp_dynamic_top_k,
    clamp_dynamic_top_p,
    clamp_dynamic_fragment_interval,
    clamp_dynamic_batch_size,
    calculate_adaptive_prosody,
)
from galgame2voice.services.tts_cache_manager import get_tts_cache_manager, TtsCacheManager
from galgame2voice.services.tts_request_builder import (
    VoiceModelMissingError,
    VoiceProfileMissingError,
    VoiceReferenceMissingError,
    _require_voice_models,
    _require_voice_reference,
    async_get_audio_duration,
    populate_voice_profile_opts,
    resolve_fallback_ref_audio,
    sanitize_dynamic_voice_options,
)
from galgame2voice.services.tts_scheduler import get_tts_scheduler, TtsPriority
from galgame2voice.services.audio_artifacts import discard_new_audio_file, write_new_audio_file

logger = logging.getLogger("galgame2voice.services.tts_service")


class TtsService:
    """
    High-level TTS coordination service.
    Synthesizes text, streams audio chunks, saves files to disk, and delegates
    to TtsCacheManager for persistent near-zero-latency audio reuse.

    IMPORTANT: By default this service binds to the application-wide shared
    GptSovitsClient singleton so that GPU inference is globally serialized by
    one mutex. Passing an explicit `client` (e.g. a mock server client) keeps
    tests isolated.
    """

    def __init__(
        self,
        client: GptSovitsClient | None = None,
        audio_dir: str | Path | None = None,
        cache_manager: TtsCacheManager | None = None,
        db_path: str | None = None,
    ):
        settings = get_settings()
        self.client = client or get_gpt_sovits_client()
        self.audio_dir = Path(audio_dir or settings.audio_dir)
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path or (cache_manager.db_path if cache_manager is not None else None)
        self.cache_manager = cache_manager or get_tts_cache_manager(
            cache_dir=self.audio_dir / "cache",
            db_path=self.db_path or settings.db_path,
        )

    @staticmethod
    def get_audio_duration(path: str | Path | None) -> float | None:
        """
        Safely inspects and measures reference audio duration in seconds.
        Returns float duration, or None if file is missing, unreadable, or invalid.
        Results are cached using stat-based keys (resolved_path, mtime_ns, size)
        in AudioSpecCache to bypass disk inspection when audio files haven't changed.
        """
        if not path:
            return None
        try:
            p = resolve_existing_audio_path(path)
            if p is None or not p.is_file():
                return None
            return _AUDIO_SPEC_CACHE.get_duration(p)
        except Exception:
            return None

    @staticmethod
    async def async_get_audio_duration(path: str | Path | None) -> float | None:
        """
        Asynchronously measures reference audio duration in seconds.
        Delegates to AudioSpecCache to keep the main asyncio event loop unblocked.
        """
        return await async_get_audio_duration(path)

    async def _resolve_fallback_ref_audio(
        self,
        opts: dict[str, Any],
        fallback_ref_audio: str | None,
        fallback_prompt_text: str | None,
        fallback_prompt_lang: str | None,
        pkg: Any | None = None,
    ) -> None:
        """Validates user-provided reference audio or falls back to profile default reference."""
        await resolve_fallback_ref_audio(
            opts=opts,
            fallback_ref_audio=fallback_ref_audio,
            fallback_prompt_text=fallback_prompt_text,
            fallback_prompt_lang=fallback_prompt_lang,
            pkg=pkg,
            duration_fn=self.async_get_audio_duration,
        )

    async def _populate_voice_profile_opts(self, opts: dict[str, Any]) -> dict[str, Any]:
        """Auto-populates active voice profile parameters, applying dynamic emotion reference audios if available."""
        return await populate_voice_profile_opts(
            opts,
            client=self.client,
            db_path=self.db_path,
            duration_fn=self.async_get_audio_duration,
        )

    def _sanitize_dynamic_voice_options(self, opts: dict[str, Any], text: str | None = None) -> dict[str, Any]:
        """Safely clamps and enriches speech prosody parameters (speed, temperature, top_k, top_p, fragment_interval, batch_size)."""
        return sanitize_dynamic_voice_options(
            opts,
            text=text,
            prosody_fn=calculate_adaptive_prosody,
            normalize_fn=normalize_japanese_for_tts,
        )

    async def synthesize(
        self,
        text: str,
        options: dict[str, Any] | None = None,
        use_cache: bool = True,
    ) -> bytes:
        """
        Synthesizes text to WAV bytes via the shared GPT-SoVITS client or cache.
        Returns cached audio bytes in <50ms on hit.
        """
        opts = dict(options or {})
        opts = await self._populate_voice_profile_opts(opts)
        opts = self._sanitize_dynamic_voice_options(opts, text=text)

        cache_key = ""
        clean_text = ""
        params_hash = ""
        if use_cache:
            cache_key, clean_text, params_hash = self.cache_manager.compute_cache_key(text, options=opts)
            opts["_normalized_text"] = clean_text
            opts["_normalized_source_text"] = text
            cached = await self.cache_manager.get(cache_key)
            if cached is not None:
                logger.debug("TTS Cache HIT for key %s ('%s')", cache_key[:12], clean_text[:20])
                return cached[0]

        async def _do_gpu_synthesis() -> bytes:
            # Several callers can miss before the first queued job finishes.
            # Recheck after admission to the serial worker to avoid re-synthesis.
            if cache_key:
                cached = await self.cache_manager.get(cache_key, record_miss=False)
                if cached is not None:
                    await self._validate_queued_cache_identity(opts)
                    return cached[0]
            logger.debug("TTS Cache MISS for key %s ('%s'), invoking GPU synthesis", cache_key[:12] if cache_key else "none", text[:20])
            audio_bytes = await self.client.synthesize(text, options=opts)
            if use_cache and audio_bytes and cache_key:
                try:
                    await self.cache_manager.put(
                        cache_key=cache_key,
                        text=text,
                        clean_text=clean_text,
                        voice_profile_id=opts.get("voice_profile_id", 1),
                        params_hash=params_hash,
                        audio_bytes=audio_bytes,
                    )
                except Exception as exc:
                    logger.warning("Failed to store synthesized audio in cache: %s", exc)
            return audio_bytes

        scheduler = get_tts_scheduler()
        priority = TtsPriority.from_options(opts)
        gen_id = opts.get("_generation_id")
        task_id = f"{gen_id}_{cache_key[:8]}_{uuid.uuid4().hex}" if gen_id and cache_key else None

        if cache_key:
            return await scheduler.schedule(
                lambda: scheduler.single_flight.execute(cache_key, _do_gpu_synthesis),
                priority=priority,
                generation_id=gen_id,
                task_id=task_id,
            )
        return await scheduler.schedule(
            _do_gpu_synthesis,
            priority=priority,
            generation_id=gen_id,
            task_id=task_id,
        )

    async def _validate_queued_cache_identity(self, opts: dict[str, Any]) -> None:
        """Recheck the pinned sources before delivering a queued cache hit."""
        await asyncio.to_thread(opts["_audio_identity"].validate_sources, opts, self.client)

    async def _write_ephemeral_audio_file(
        self,
        audio_bytes: bytes,
        filename_prefix: str,
    ) -> tuple[str, Path, int]:
        """Writes audio bytes to a new file in audio_dir and returns (url_path, local_file_path, byte_count)."""
        filename = f"{filename_prefix}_{uuid.uuid4().hex[:12]}.wav"
        file_path = self.audio_dir / filename
        await write_new_audio_file(file_path, audio_bytes)
        url_path = f"/audio/{filename}"
        return url_path, file_path, len(audio_bytes)

    async def synthesize_to_file(
        self,
        text: str,
        options: dict[str, Any] | None = None,
        filename_prefix: str = "voice",
        use_cache: bool = True,
    ) -> tuple[str, Path, int]:
        """
        Synthesizes text and saves or retrieves the resulting WAV file.
        Returns (url_path, local_file_path, byte_count).

        A dict passed as ``options["_cache_outcome"]`` gets ``cached`` set to
        whether the file came from the cache instead of a new synthesis; the
        cache serves new syntheses under the same ``/audio/cache/`` URLs.
        """
        opts = dict(options or {})
        outcome = opts.pop("_cache_outcome", None)
        if not isinstance(outcome, dict):
            outcome = {}
        outcome["cached"] = False
        opts = await self._populate_voice_profile_opts(opts)
        opts = self._sanitize_dynamic_voice_options(opts, text=text)

        scheduler = get_tts_scheduler()
        priority = TtsPriority.from_options(opts)
        gen_id = opts.get("_generation_id")

        # Privacy mode keeps no cache; the reply still needs a playable file.
        use_cache = use_cache and not get_settings().privacy_mode
        if use_cache:
            cache_key, clean_text, params_hash = self.cache_manager.compute_cache_key(text, options=opts)
            opts["_normalized_text"] = clean_text
            opts["_normalized_source_text"] = text
            cached = await self.cache_manager.get_file(cache_key)
            if cached is not None:
                logger.debug("TTS Cache HIT (file) for key %s -> %s", cache_key[:12], cached[0])
                outcome["cached"] = True
                return cached

            task_id = f"{gen_id}_{cache_key[:8]}_{uuid.uuid4().hex}" if gen_id else None

            # A preceding bytes/file job may populate the shared cache while queued.
            async def _do_synth_file() -> tuple[str, Path, int]:
                outcome["synth_started_at"] = time.perf_counter()
                cached = await self.cache_manager.get_file(cache_key, record_miss=False)
                if cached is not None:
                    await self._validate_queued_cache_identity(opts)
                    outcome["cached"] = True
                    return cached
                audio_b = await self.client.synthesize(text, options=opts)
                if audio_b and cache_key:
                    try:
                        return await self.cache_manager.put(
                            cache_key=cache_key,
                            text=text,
                            clean_text=clean_text,
                            voice_profile_id=opts.get("voice_profile_id", 1),
                            params_hash=params_hash,
                            audio_bytes=audio_b,
                        )
                    except Exception as exc:
                        logger.warning("TTS cache put failed, writing ephemeral file instead: %s", exc)
                return await self._write_ephemeral_audio_file(audio_b, filename_prefix)

            return await scheduler.schedule(
                lambda: scheduler.single_flight.execute(f"file_{cache_key}", _do_synth_file),
                priority=priority,
                generation_id=gen_id,
                task_id=task_id,
            )

        # Ephemeral non-cached file write (when use_cache=False)
        owned_file = None
        abandoned = False
        async def _do_ephemeral_file() -> tuple[str, Path, int]:
            nonlocal owned_file
            outcome["synth_started_at"] = time.perf_counter()
            audio_bytes = await self.client.synthesize(text, options=opts)
            if abandoned:
                raise asyncio.CancelledError()
            result = await self._write_ephemeral_audio_file(audio_bytes, filename_prefix)
            owned_file = result[1]
            if abandoned:
                await discard_new_audio_file(owned_file)
                raise asyncio.CancelledError()
            return result

        try:
            return await scheduler.schedule(
                _do_ephemeral_file,
                priority=priority,
                generation_id=gen_id,
            )
        except BaseException:
            # A completed job can lose its recipient while its result is being
            # delivered. This path owns only unique, uncached files; shared cache
            # and cache-fallback results retain their existing lifetime.
            abandoned = True
            if owned_file is not None:
                await discard_new_audio_file(owned_file)
            raise

    async def stream_tts(
        self,
        text: str,
        options: dict[str, Any] | None = None,
        chunk_size: int = 4096,
        use_cache: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        """Streams audio chunks from cache or the shared GPT-SoVITS client."""
        opts = dict(options or {})
        opts = await self._populate_voice_profile_opts(opts)
        opts = self._sanitize_dynamic_voice_options(opts, text=text)

        cache_key = ""
        clean_text = ""
        params_hash = ""
        if use_cache:
            cache_key, clean_text, params_hash = self.cache_manager.compute_cache_key(text, options=opts)
            opts["_normalized_text"] = clean_text
            opts["_normalized_source_text"] = text
            # Probe by reading the first bounded chunk, rather than loading the
            # whole clip before streaming it. One playback records one hit.
            async with aclosing(self.cache_manager.stream_cached(
                cache_key, chunk_size=chunk_size, record_miss=True,
            )) as cached_stream:
                first_chunk = await anext(cached_stream, None)
                if first_chunk is not None:
                    yield first_chunk
                    async for chunk in cached_stream:
                        yield chunk
                    return

        scheduler = get_tts_scheduler()
        priority = TtsPriority.from_options(opts)

        gen_id = opts.get("_generation_id")
        task_id = opts.get("_task_id")

        collected_chunks = []
        upstream_complete = False
        completed_normally = False
        reused_cached_audio = False

        async def _stream_upstream() -> AsyncGenerator[bytes, None]:
            nonlocal upstream_complete, reused_cached_audio
            # A preceding bytes/file job may have filled the cache while this
            # stream waited for the worker. Recheck without counting a second
            # miss, and keep replay bounded and read-only.
            if use_cache and cache_key:
                async with aclosing(self.cache_manager.stream_cached(
                    cache_key, chunk_size=chunk_size, record_miss=False,
                )) as cached_stream:
                    first_chunk = await anext(cached_stream, None)
                    if first_chunk is not None:
                        await self._validate_queued_cache_identity(opts)
                        reused_cached_audio = True
                        yield first_chunk
                        async for chunk in cached_stream:
                            yield chunk
                        return
            async with aclosing(self.client.stream_tts(text, options=opts, chunk_size=chunk_size)) as upstream:
                async for chunk in upstream:
                    yield chunk
            upstream_complete = True

        try:
            async with aclosing(scheduler.schedule_stream(
                _stream_upstream,
                priority=priority,
                generation_id=gen_id,
                task_id=task_id,
            )) as scheduled_stream:
                async for chunk in scheduled_stream:
                    if use_cache and cache_key and not reused_cached_audio:
                        collected_chunks.append(chunk)
                    yield chunk
            # A cancelled generation ends the scheduled stream without raising;
            # only actual upstream EOF plus a fully drained buffer is cacheable.
            completed_normally = upstream_complete
        finally:
            if completed_normally and use_cache and collected_chunks and cache_key:
                full_bytes = b"".join(collected_chunks)
                if full_bytes:
                    try:
                        await self.cache_manager.put(
                            cache_key=cache_key,
                            text=text,
                            clean_text=clean_text,
                            voice_profile_id=opts.get("voice_profile_id", 1),
                            params_hash=params_hash,
                            audio_bytes=full_bytes,
                        )
                    except Exception as exc:
                        logger.debug("Failed to cache streamed TTS chunks: %s", exc)


__all__ = [
    "GptSovitsClient",
    "TtsService",
    "VoiceModelMissingError",
    "VoiceProfileMissingError",
    "VoiceReferenceMissingError",
    "_require_voice_models",
    "_require_voice_reference",
    "async_get_audio_duration",
    "clean_japanese_parentheses",
    "normalize_japanese_for_tts",
    "resolve_tts_options",
    "TTS_PRESETS",
    "DYNAMIC_SPEED_MIN",
    "DYNAMIC_SPEED_MAX",
    "DYNAMIC_TEMP_MIN",
    "DYNAMIC_TEMP_MAX",
    "clamp_dynamic_speed",
    "clamp_dynamic_temperature",
    "clamp_dynamic_top_k",
    "clamp_dynamic_top_p",
    "clamp_dynamic_fragment_interval",
    "clamp_dynamic_batch_size",
    "calculate_adaptive_prosody",
]
