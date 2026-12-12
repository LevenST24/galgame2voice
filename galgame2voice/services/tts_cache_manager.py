"""
Persistent TTS Offline Audio Cache Manager for galgame2voice.
Provides deterministic SHA256 canonical hashing, sub-50ms cache hits,
SQLite metadata indexing, and automatic LRU capacity pruning.
"""

import asyncio
import hashlib
import json
import logging
import os
import stat
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, AsyncGenerator

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db, get_database_path, immediate_transaction
from galgame2voice.services.gpt_sovits_client import (
    normalize_japanese_for_tts,
)
from galgame2voice.services.tts_options import resolve_default_text_split_method, resolve_tts_options
from galgame2voice.utils.async_tasks import drain_background_tasks
from galgame2voice.services.audio_identity import AudioIdentity, database_scope

logger = logging.getLogger("galgame2voice.services.tts_cache_manager")


def _is_corrupt_cached_wav(header: bytes, file_size: int) -> bool:
    if file_size <= 0 or header[:4] == b"\x00\x00\x00\x00":
        return True
    if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        riff_size = int.from_bytes(header[4:8], "little")
        return file_size < 44 or (0 < riff_size < 0x7FFFFFFF and file_size < riff_size + 8)
    return False


def _cached_wav_intact_sync(file_path: Path, file_size: int) -> bool:
    try:
        with open(file_path, "rb") as handle:
            if not _is_corrupt_cached_wav(handle.read(12), file_size):
                return True
        file_path.unlink(missing_ok=True)
    except OSError:
        pass
    return False

# v3 also includes database scope, effective endpoint and full file revisions.
# Keep earlier files playable from history without reusing them for new requests.
_CACHE_KEY_VERSION = 3

# Sentinel for "the previous cache row could not be read", which is distinct from
# None ("no previous row exists" = this write is an INSERT).
_STATS_UNKNOWN = object()
_MAX_FAILED_READS = 256
_DISK_STREAM_READ_BYTES = 65536


class CachedAudioReadError(OSError):
    """A cached stream failed after bytes had already reached its consumer."""


def _get_prof_val(prof: Any, attr: str, default: Any = "") -> Any:
    """Helper to extract attribute or key from voice profile object or dictionary."""
    if prof is None:
        return default
    if isinstance(prof, dict):
        return prof.get(attr, default)
    return getattr(prof, attr, default)


def _extract_voice_profile_cache_fields(
    opts: dict[str, Any],
    voice_profile: Any | None,
) -> dict[str, Any]:
    """Extracts voice profile parameters from opts or fallback voice_profile object."""
    voice_profile_id = opts.get("voice_profile_id") or _get_prof_val(voice_profile, "id", 1)
    gpt_weights = opts.get("gpt_weights_path", "")
    sovits_weights = opts.get("sovits_weights_path", "")
    ref_audio = opts.get("ref_audio_path") or opts.get("refer_audio_path", "")
    prompt_pinned = bool(opts.get("_profile_prompt_resolved")) and opts.get("prompt_text") is not None
    prompt_text = opts["prompt_text"] if prompt_pinned else opts.get("prompt_text") or opts.get("refer_text", "")
    prompt_lang = opts.get("prompt_lang") or opts.get("refer_language") or opts.get("prompt_language", "ja")
    text_lang = opts.get("text_lang") or opts.get("text_language", "ja")

    if voice_profile is not None:
        if not gpt_weights:
            gpt_weights = _get_prof_val(voice_profile, "gpt_weights_path", "")
        if not sovits_weights:
            sovits_weights = _get_prof_val(voice_profile, "sovits_weights_path", "")
        if not ref_audio:
            ref_audio = _get_prof_val(voice_profile, "ref_audio_path", "")
        if not prompt_text and not prompt_pinned:
            prompt_text = _get_prof_val(voice_profile, "prompt_text", "")
        if not prompt_lang:
            prompt_lang = _get_prof_val(voice_profile, "prompt_lang", "")
        if not text_lang:
            text_lang = _get_prof_val(voice_profile, "text_lang", "")

    return {
        "voice_profile_id": voice_profile_id,
        "gpt_weights": gpt_weights,
        "sovits_weights": sovits_weights,
        "ref_audio": ref_audio,
        "prompt_text": prompt_text,
        "prompt_lang": prompt_lang,
        "text_lang": text_lang,
    }


def _build_canonical_params_dict(
    opts: dict[str, Any],
    prof_fields: dict[str, Any],
    clean_text: str,
) -> dict[str, Any]:
    """Builds canonical parameter dictionary for cache key hashing."""
    # Apply the same alias precedence, preset defaults and numeric bounds as
    # the engine payload; raw options otherwise collide on speed/temp/preset.
    resolved = resolve_tts_options(opts)
    speed = resolved["speed_factor"]
    speed_str = f"{speed:.3f}"
    temperature = resolved["temperature"]
    temp_str = f"{temperature:.3f}"
    top_k = resolved["top_k"]
    top_p = resolved["top_p"]
    top_p_str = f"{top_p:.3f}"
    seed = resolved["seed"]
    batch_size = resolved["batch_size"]
    if any(isinstance(opts.get(k), str) and opts[k].strip() for k in ("text_split_method", "cut_option", "how_to_cut")):
        text_split_method = resolve_default_text_split_method(None, opts)
    else:
        text_split_method = "cut0" if len(clean_text) <= 80 else "cut2"
    fragment_interval = resolved["fragment_interval"]
    frag_str = f"{fragment_interval:.3f}"

    identity = opts.get("_audio_identity")
    if not isinstance(identity, AudioIdentity):
        identity = AudioIdentity.capture({**opts,
            "gpt_weights_path": prof_fields["gpt_weights"],
            "sovits_weights_path": prof_fields["sovits_weights"],
            "ref_audio_path": prof_fields["ref_audio"],
        })

    return {
        "voice_profile_id": prof_fields["voice_profile_id"],
        "gpt_weights": identity.gpt.fingerprint(),
        "sovits_weights": identity.sovits.fingerprint(),
        "ref_audio": identity.reference.fingerprint(),
        "engine_url": identity.engine_url,
        "prompt_text": str(prof_fields["prompt_text"]),
        "prompt_lang": str(prof_fields["prompt_lang"]).lower(),
        "text_lang": str(prof_fields["text_lang"]).lower(),
        "speed": speed_str,
        "temperature": temp_str,
        "top_k": top_k,
        "top_p": top_p_str,
        "seed": seed,
        "batch_size": batch_size,
        "text_split_method": text_split_method,
        "fragment_interval": frag_str,
    }


class TtsCacheManager:
    """
    Manages persistent disk & SQLite cache for synthesized TTS audio.
    Ensures zero GPU inference latency (<50ms) for repeated voicelines and static dialogue.
    """

    def __init__(
        self,
        cache_dir: str | Path | None = None,
        db_path: str | Path | None = None,
        max_cache_mb: int = 1024,
        max_entries: int = 5000,
        max_mem_entries: int = 128,
        max_mem_mb: int = 64,
    ) -> None:
        settings = get_settings()
        self.audio_root = Path(settings.audio_dir)
        self.cache_dir = Path(cache_dir or (self.audio_root / "cache"))
        self.db_path = str(db_path) if db_path is not None else get_database_path()
        self.max_cache_mb = max_cache_mb
        self.max_entries = max_entries
        self.max_mem_entries = max_mem_entries
        self.max_mem_bytes = max(max_mem_mb, 1) * 1024 * 1024

        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._hits: int = 0
        self._misses: int = 0
        self._lock = asyncio.Lock()
        self._prune_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        # High-speed In-Memory LRU Cache layer (<0.1ms access time)
        self._mem_cache: OrderedDict[str, bytes] = OrderedDict()
        self._failed_reads: OrderedDict[str, tuple[int, ...]] = OrderedDict()
        self._mem_bytes_total: int = 0
        self._touch_throttle: dict[str, float] = {}
        # Batch write cache access times: in-memory buffer protected by self._lock
        self._dirty_touches: dict[str, int] = {}
        self._flush_interval: float = 15.0
        self._flush_task: asyncio.Task | None = None
        # Strong references for fire-and-forget background tasks (prevent GC mid-flight).
        self._bg_tasks: set = set()
        # In-memory disk cache metadata tracking to avoid DB/disk scans on every synthesis
        self._disk_bytes_total: int | None = None
        self._disk_files_total: int | None = None
        self._stats_initialized: bool = False
        self._ensure_flusher_running()

    def _mem_cache_discard(self, cache_key: str) -> None:
        evicted = self._mem_cache.pop(cache_key, None)
        if evicted is not None:
            self._mem_bytes_total -= len(evicted)
        self._touch_throttle.pop(cache_key, None)

    def _mem_cache_store(self, cache_key: str, audio_bytes: bytes) -> None:
        self._mem_cache_discard(cache_key)
        # A single large clip must not exceed the budget or evict every small
        # hot entry. It remains available from the persistent disk tier.
        if len(audio_bytes) > self.max_mem_bytes or self.max_mem_entries <= 0:
            return
        self._mem_cache[cache_key] = audio_bytes
        self._mem_bytes_total += len(audio_bytes)
        self._mem_cache.move_to_end(cache_key)
        while self._mem_cache and (
            len(self._mem_cache) > self.max_mem_entries
            or self._mem_bytes_total > self.max_mem_bytes
        ):
            _, evicted = self._mem_cache.popitem(last=False)
            self._mem_bytes_total -= len(evicted)

    @staticmethod
    def _file_revision(file_stat: os.stat_result) -> tuple[int, ...]:
        # Windows path stat and handle fstat can report different ctime values
        # for the same file. Use identity fields shared by both APIs.
        return (file_stat.st_dev, file_stat.st_ino, file_stat.st_size,
                file_stat.st_mtime_ns)

    def _failed_read_matches_locked(self, cache_key: str, file_stat: os.stat_result) -> bool:
        failed = self._failed_reads.get(cache_key)
        if failed is None:
            return False
        if failed == self._file_revision(file_stat):
            self._failed_reads.move_to_end(cache_key)
            return True
        self._failed_reads.pop(cache_key, None)
        return False

    async def _remember_failed_read(
        self, cache_key: str, file_path: Path, revision: tuple[int, ...], *, short_read: bool = False,
    ) -> None:
        # Do not discard a newer successful write because an older reader failed.
        # Preserve the original file; a later synthesis can replace it atomically.
        async with self._write_lock:
            try:
                current = await asyncio.to_thread(file_path.stat)
            except OSError:
                return
            current_revision = self._file_revision(current)
            if current_revision != revision:
                # An in-place truncation changes size/mtime but keeps the opened
                # file identity. Atomic replacement by a newer writer does not.
                if not (short_read and revision[1] and current_revision[:2] == revision[:2]
                        and current_revision[2] < revision[2]):
                    return
                revision = current_revision
            async with self._lock:
                self._mem_cache_discard(cache_key)
                self._failed_reads[cache_key] = revision
                self._failed_reads.move_to_end(cache_key)
                while len(self._failed_reads) > _MAX_FAILED_READS:
                    self._failed_reads.popitem(last=False)

    def _update_disk_stats_after_write(self, file_size: int, prev_file_size: int | None) -> None:
        """Updates in-memory disk cache size delta after writing an entry."""
        if prev_file_size is _STATS_UNKNOWN:
            # The previous row could not be read, so this write may
            # be an INSERT or an UPSERT overwrite: invalidate the
            # stats and let the next prune/get_stats rebuild them
            # from the DB truth instead of double-counting.
            self._disk_bytes_total = None
            self._disk_files_total = None
            self._stats_initialized = False
        elif self._disk_bytes_total is not None:
            # Delta-based update: an UPSERT replaces the old row, so
            # only the size difference counts; a fresh key adds a file.
            delta = file_size - (prev_file_size or 0)
            self._disk_bytes_total += delta
            if prev_file_size is None:
                self._disk_files_total = (self._disk_files_total or 0) + 1

    def _spawn_background(self, coro: Any) -> None:
        """Runs a coroutine in the background with strong ref (prevents GC mid-flight)."""
        try:
            task = asyncio.create_task(coro)
            self._bg_tasks.add(task)

            def _on_done(t: asyncio.Task) -> None:
                self._bg_tasks.discard(t)
                if not t.cancelled():
                    _ = t.exception()

            task.add_done_callback(_on_done)
        except RuntimeError:
            pass

    def _throttle_touch(self, cache_key: str) -> bool:
        """Records a throttled DB touch; returns True when a touch should be scheduled.

        The throttle map is bounded: entries older than 60s are dropped once the map
        grows past 4x the in-memory entry cap, so long uptimes with many distinct
        keys cannot grow it without limit. If still exceeding bounds under high key churn,
        oldest entries are pruned to enforce a strict hard cap.
        """
        now = time.time()
        throttle = self._touch_throttle
        if cache_key in throttle and (now - throttle[cache_key] <= 5.0):
            return False
        max_bound = max(self.max_mem_entries * 4, 128)
        if len(throttle) > max_bound:
            cutoff = now - 60.0
            expired_keys = [k for k, ts in list(throttle.items()) if ts < cutoff]
            for k in expired_keys:
                throttle.pop(k, None)
            if len(throttle) > max_bound:
                excess = len(throttle) - max_bound
                sorted_keys = sorted(throttle.keys(), key=lambda k: throttle.get(k, 0.0))
                for k in sorted_keys[:excess]:
                    throttle.pop(k, None)
        throttle[cache_key] = now
        return True

    def _ensure_flusher_running(self) -> None:
        """Ensures that the periodic background flusher task is running."""
        if self._flush_task is None or self._flush_task.done():
            try:
                loop = asyncio.get_running_loop()
                if loop.is_running():
                    self._flush_task = loop.create_task(self._periodic_flush_loop())

                    def _on_flusher_done(t: asyncio.Task) -> None:
                        if not t.cancelled():
                            _ = t.exception()

                    self._flush_task.add_done_callback(_on_flusher_done)
            except RuntimeError:
                pass

    async def _periodic_flush_loop(self) -> None:
        """Periodically flushes accumulated dirty touches to the database."""
        try:
            while True:
                await asyncio.sleep(self._flush_interval)
                await self._flush_dirty_touches()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("TTS cache periodic flusher encountered unexpected error: %s", exc)

    async def _flush_dirty_touches(self) -> None:
        """Flushes accumulated dirty touches to the database in a single batch transaction."""
        async with self._lock:
            if not self._dirty_touches:
                return
            touches = self._dirty_touches
            self._dirty_touches = {}

        try:
            loop = asyncio.get_running_loop()
            if not loop.is_running() or loop.is_closed():
                return
            async with get_db(self.db_path) as conn:
                await crud.batch_touch_tts_cache_entries(conn, touches)
        except Exception as exc:
            logger.debug("Non-critical: could not batch touch tts_cache_entries: %s", exc)
            async with self._lock:
                for k, v in touches.items():
                    self._dirty_touches[k] = self._dirty_touches.get(k, 0) + v

    async def aclose(self) -> None:
        """Waits for pending background tasks (DB touches, pruning) to finish.

        Flushes buffered dirty touches to database in a single batch transaction.
        """
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            try:
                await self._flush_task
            except (asyncio.CancelledError, Exception):
                pass
            self._flush_task = None

        await self._flush_dirty_touches()

        await drain_background_tasks(self._bg_tasks, timeout=5.0)

    def _record_hit_locked(self, cache_key: str) -> None:
        """Records a cache hit, queues batched DB touch, and ensures flusher is running. Must be called under self._lock."""
        self._hits += 1
        self._dirty_touches[cache_key] = self._dirty_touches.get(cache_key, 0) + 1
        self._ensure_flusher_running()

    def _record_miss_discard_locked(self, cache_key: str, *, record_miss: bool = True) -> None:
        """Evicts cache key from in-memory cache and records a cache miss. Must be called under self._lock."""
        self._mem_cache_discard(cache_key)
        if record_miss:
            self._misses += 1

    def compute_cache_key(
        self,
        text: str,
        options: dict[str, Any] | None = None,
        voice_profile: Any | None = None,
    ) -> tuple[str, str, str]:
        """
        Computes canonical SHA256 cache key from normalized text and inference parameters.
        Returns:
            (cache_key_sha256, clean_text, params_hash_sha256)
        """
        opts = dict(options or {})
        cached_clean = opts.get("_normalized_text")
        if isinstance(cached_clean, str) and (
            "_normalized_source_text" not in opts or opts["_normalized_source_text"] == text
        ):
            clean_text = cached_clean.strip()
        else:
            clean_text = normalize_japanese_for_tts(text).strip()

        prof_fields = _extract_voice_profile_cache_fields(opts, voice_profile)
        params_dict = _build_canonical_params_dict(opts, prof_fields, clean_text)
        params_dict["database"] = database_scope(self.db_path)

        params_json = json.dumps(params_dict, sort_keys=True, separators=(",", ":"))
        params_hash = hashlib.sha256(params_json.encode("utf-8")).hexdigest()

        canonical_payload = {
            "cache_key_version": _CACHE_KEY_VERSION,
            "clean_text": clean_text,
            "params": params_dict,
        }
        canonical_json = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"))
        cache_key = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

        return cache_key, clean_text, params_hash

    async def get_file(
        self, cache_key: str, *, record_miss: bool = True,
    ) -> tuple[str, Path, int] | None:
        """Returns validated file metadata without reading or retaining audio bytes."""
        if get_settings().privacy_mode:
            return None

        file_path = self.cache_dir / f"{cache_key}.wav"
        try:
            file_stat = file_path.stat()
            valid = stat.S_ISREG(file_stat.st_mode) and file_stat.st_size > 0
        except OSError:
            valid = False
        if not valid:
            async with self._lock:
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
            return None

        async with self._lock:
            if self._failed_read_matches_locked(cache_key, file_stat):
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
                return None
        if not await asyncio.to_thread(_cached_wav_intact_sync, file_path, file_stat.st_size):
            async with self._lock:
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
            return None
        async with self._lock:
            if cache_key in self._mem_cache:
                self._mem_cache.move_to_end(cache_key)
            self._record_hit_locked(cache_key)
        return f"/audio/cache/{cache_key}.wav", file_path, file_stat.st_size

    async def get(self, cache_key: str, *, record_miss: bool = True) -> tuple[bytes, str, int] | None:
        """
        Retrieves cached audio bytes and URL for the given cache key.
        Checks high-speed in-memory LRU cache first (<0.005ms), falling back to disk (<15ms).
        Returns (audio_bytes, url_path, file_size) if hit, None if miss.
        Internal rechecks of an already recorded miss use record_miss=False.
        """
        try:
            if get_settings().privacy_mode:
                return None
        except Exception as exc:
            logger.debug("Failed checking privacy_mode: %s", exc)

        url_path = f"/audio/cache/{cache_key}.wav"

        # 1. Fast path: In-Memory LRU Cache hit (<0.005ms, pure RAM dictionary lookup under lock)
        async with self._lock:
            if cache_key in self._mem_cache:
                self._mem_cache.move_to_end(cache_key)
                data = self._mem_cache[cache_key]
                self._record_hit_locked(cache_key)
                return data, url_path, len(data)

        # 2. Slow path: Disk & SQLite cache (miss in memory)
        file_path = self.cache_dir / f"{cache_key}.wav"

        # Verify disk file presence and non-zero size to detect manual unlinking or corruption
        if not file_path.exists():
            async with self._lock:
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
            return None

        try:
            file_stat = file_path.stat()
            file_size = file_stat.st_size
        except OSError:
            async with self._lock:
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
            return None

        if file_size == 0:
            # Corrupted 0-byte file on disk -> evict from memory cache and delete
            async with self._lock:
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
            try:
                file_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

        async with self._lock:
            if self._failed_read_matches_locked(cache_key, file_stat):
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
                return None

        short_read = False
        try:
            audio_bytes = await asyncio.to_thread(file_path.read_bytes)
            if len(audio_bytes) < file_size:
                short_read = True
                raise OSError("Cached audio was truncated while reading")
            if _is_corrupt_cached_wav(audio_bytes[:12], len(audio_bytes)):
                await asyncio.to_thread(file_path.unlink, True)
                async with self._lock:
                    self._record_miss_discard_locked(cache_key, record_miss=record_miss)
                return None
            async with self._lock:
                self._record_hit_locked(cache_key)
                # Populate In-Memory LRU Cache
                self._mem_cache_store(cache_key, audio_bytes)
            return audio_bytes, url_path, len(audio_bytes)
        except Exception as e:
            logger.warning("Failed to read cache file %s: %s", file_path, e)
            await self._remember_failed_read(
                cache_key, file_path, self._file_revision(file_stat), short_read=short_read,
            )
            async with self._lock:
                if record_miss:
                    self._misses += 1
            return None

    async def stream_cached(
        self,
        cache_key: str,
        chunk_size: int = 4096,
        *,
        record_miss: bool = False,
    ) -> AsyncGenerator[bytes, None]:
        """
        Streams cached audio chunks directly from in-memory cache or disk cache.
        Yields disk reads chunk by chunk; files within max_mem_bytes are additionally buffered
        in full to populate the in-memory cache.
        """
        try:
            if get_settings().privacy_mode:
                return
        except Exception as exc:
            logger.debug("Failed checking privacy_mode: %s", exc)

        mem_data = None
        bounded_chunk_size = chunk_size if chunk_size > 0 else 4096

        async with self._lock:
            if cache_key in self._mem_cache:
                self._mem_cache.move_to_end(cache_key)
                mem_data = self._mem_cache[cache_key]
                self._record_hit_locked(cache_key)

        if mem_data is not None:
            for i in range(0, len(mem_data), bounded_chunk_size):
                yield mem_data[i:i + bounded_chunk_size]
            return

        file_path = self.cache_dir / f"{cache_key}.wav"
        try:
            file_stat = file_path.stat()
            sz = file_stat.st_size
            valid = stat.S_ISREG(file_stat.st_mode) and sz > 0
        except OSError:
            valid = False
        if not valid:
            async with self._lock:
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
            return

        async with self._lock:
            if self._failed_read_matches_locked(cache_key, file_stat):
                self._record_miss_discard_locked(cache_key, record_miss=record_miss)
                return

        should_buffer = (sz <= self.max_mem_bytes)
        collected = bytearray() if should_buffer else None

        hit_recorded = False
        revision = self._file_revision(file_stat)
        short_read = False
        try:
            # Opening the file is a syscall too: keep it off the event loop, the
            # same way the reads below already are. Use unbuffered FileIO so the
            # first read stays bounded to chunk_size (no oversized hidden buffer
            # pre-read) while subsequent reads batch 64 KiB per thread hop.
            file_handle = await asyncio.to_thread(open, file_path, "rb", buffering=0)
            try:
                opened_stat = await asyncio.to_thread(os.fstat, file_handle.fileno())
                revision = self._file_revision(opened_stat)
                expected_size = opened_stat.st_size
                bytes_read = 0
                batch_read_size = max(bounded_chunk_size, _DISK_STREAM_READ_BYTES)
                while True:
                    read_size = bounded_chunk_size if bytes_read == 0 else batch_read_size
                    block = await asyncio.to_thread(file_handle.read, read_size)
                    if not block:
                        if bytes_read < expected_size:
                            short_read = True
                            raise OSError("Cached audio ended before its recorded size")
                        break
                    if bytes_read == 0 and _is_corrupt_cached_wav(block[:12], expected_size):
                        break
                    bytes_read += len(block)
                    if not hit_recorded:
                        async with self._lock:
                            self._record_hit_locked(cache_key)
                        hit_recorded = True
                    if should_buffer and collected is not None:
                        if len(collected) + len(block) <= self.max_mem_bytes:
                            collected.extend(block)
                        else:
                            # A file may grow between stat and read. Drop its
                            # optional RAM copy while continuing bounded reads.
                            collected = None
                    if len(block) <= bounded_chunk_size:
                        yield block
                    else:
                        for offset in range(0, len(block), bounded_chunk_size):
                            yield block[offset : offset + bounded_chunk_size]
            finally:
                await asyncio.to_thread(file_handle.close)
            if not hit_recorded:
                await asyncio.to_thread(file_path.unlink, True)
                return

            if hit_recorded and collected is not None:
                async with self._lock:
                    self._mem_cache_store(cache_key, bytes(collected))
        except Exception as exc:
            logger.warning("stream_cached failed for %s: %s", file_path, exc)
            await self._remember_failed_read(cache_key, file_path, revision, short_read=short_read)
            if hit_recorded:
                raise CachedAudioReadError(
                    "缓存语音读取中断，请重新请求本句语音；若仍失败，请检查数据目录的读写权限。"
                ) from exc
        finally:
            if not hit_recorded:
                async with self._lock:
                    self._record_miss_discard_locked(cache_key, record_miss=record_miss)

    @staticmethod
    def _write_audio_file_sync(file_path: Path, audio_bytes: bytes) -> None:
        """Atomic write to file via unique temp file with Windows AV transient lock retries."""
        tmp_path = file_path.with_name(f"{uuid.uuid4().hex[:12]}.tmp.wav")
        try:
            with tmp_path.open("wb") as handle:
                handle.write(audio_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(5):
                try:
                    tmp_path.replace(file_path)
                    return
                except (PermissionError, OSError) as err:
                    if attempt == 4:
                        tmp_path.unlink(missing_ok=True)
                        raise err
                    time.sleep(0.005 * (attempt + 1))
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    async def _persist_cache_metadata(
        self,
        cache_key: str,
        text: str,
        clean_text: str,
        voice_profile_id: int | None,
        params_hash: str,
        file_path: Path,
        file_size: int,
        duration_ms: int,
    ) -> None:
        """Persists cache metadata row into SQLite with locked/busy backoff and auto-init retry."""
        last_exc = None
        for db_attempt in range(5):
            try:
                async with get_db(self.db_path) as conn:
                    await crud.upsert_tts_cache_entry(
                        conn=conn,
                        cache_key=cache_key,
                        text=text,
                        clean_text=clean_text,
                        voice_profile_id=voice_profile_id or 1,
                        params_hash=params_hash,
                        file_path=str(file_path),
                        file_size=file_size,
                        duration_ms=duration_ms,
                    )
                return
            except Exception as exc:
                last_exc = exc
                if ("locked" in str(exc).lower() or "busy" in str(exc).lower()) and db_attempt < 4:
                    await asyncio.sleep(0.02 * (db_attempt + 1))
                    continue
                if "no such table" in str(exc).lower():
                    try:
                        from galgame2voice.database.session import init_db
                        await init_db(self.db_path)
                        continue
                    except Exception as init_err:
                        logger.warning("Failed to auto-init DB in TtsCacheManager: %s", init_err)
                logger.warning("Failed to insert tts_cache_entry in DB: %s", exc)
                break

        try:
            # Clean up orphaned cache file on disk if DB metadata persistence failed
            await asyncio.to_thread(file_path.unlink, missing_ok=True)
        except OSError:
            # Best-effort unlink; suppress OSError so primary RuntimeError is raised
            pass
        raise RuntimeError(f"Failed to persist cache entry metadata for key {cache_key}: {last_exc}") from last_exc

    async def put(
        self,
        cache_key: str,
        text: str,
        clean_text: str,
        voice_profile_id: int | None,
        params_hash: str,
        audio_bytes: bytes,
        duration_ms: int = 0,
    ) -> tuple[str, Path, int]:
        """
        Persists synthesized audio bytes to disk, memory cache, and registers metadata in SQLite.
        Returns (url_path, local_file_path, byte_count).
        """
        if not audio_bytes:
            raise ValueError("Cannot cache empty audio bytes")

        try:
            if get_settings().privacy_mode:
                return "", Path(""), len(audio_bytes)
        except Exception as exc:
            logger.debug("Failed checking privacy_mode: %s", exc)

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        file_path = self.cache_dir / f"{cache_key}.wav"

        # upsert_tts_cache_entry is an UPSERT: on a repeated key the row is
        # replaced, not added. Read the previous file_size up front so the
        # in-memory disk stats are adjusted by the delta instead of being
        # double-counted on every re-synthesis of the same key.
        # _STATS_UNKNOWN distinguishes "query failed, INSERT/UPDATE unknown"
        # from prev_file_size=None which unambiguously means "no previous row"
        # (i.e. this write inserts a new cache entry).
        async with self._write_lock:
            # Read the old size after admission: a preceding writer may have
            # overwritten this key while we were waiting for the write lock.
            prev_file_size: int | None = _STATS_UNKNOWN
            try:
                async with get_db(self.db_path) as _conn:
                    _prev = await crud.get_tts_cache_entry(_conn, cache_key)
                    prev_file_size = _prev.file_size if _prev is not None else None
            except Exception as exc:
                logger.debug("Could not read previous cache entry for %s: %r", cache_key, exc)

            try:
                await asyncio.to_thread(self._write_audio_file_sync, file_path, audio_bytes)
                file_size = len(audio_bytes)
                url_path = f"/audio/cache/{cache_key}.wav"

                await self._persist_cache_metadata(
                    cache_key=cache_key,
                    text=text,
                    clean_text=clean_text,
                    voice_profile_id=voice_profile_id,
                    params_hash=params_hash,
                    file_path=file_path,
                    file_size=file_size,
                    duration_ms=duration_ms,
                )

                # Populate In-Memory LRU Cache only after successful persistence
                async with self._lock:
                    self._failed_reads.pop(cache_key, None)
                    self._mem_cache_store(cache_key, audio_bytes)
                    self._update_disk_stats_after_write(file_size, prev_file_size)
            except Exception:
                async with self._lock:
                    self._mem_cache_discard(cache_key)
                raise

        # Check if cache capacity threshold could be exceeded before triggering pruning
        limit_bytes = self.max_cache_mb * 1024 * 1024
        limit_entries = self.max_entries

        should_prune = (
            not self._stats_initialized
            or self._disk_bytes_total is None
            or self._disk_bytes_total > limit_bytes
            or (self._disk_files_total is not None and self._disk_files_total > limit_entries)
        )

        # Trigger background pruning only when capacity limit is approached or metadata is uninitialized
        if should_prune:
            self._spawn_background(self._check_and_prune())

        return url_path, file_path, file_size

    async def _check_and_prune(self) -> None:
        """Asynchronously checks if capacity thresholds are exceeded and prunes LRU entries.
        Guarded by _prune_lock to coalesce redundant triggers and prevent concurrent stampedes."""
        if self._prune_lock.locked():
            return
        async with self._prune_lock:
            try:
                await self.prune(
                    max_mb=self.max_cache_mb,
                    max_entries=self.max_entries,
                )
            except Exception as exc:
                logger.debug("Error during automatic cache pruning: %s", exc)

    @staticmethod
    async def _try_unlink_cache_file(file_p: Path) -> bool:
        """Attempts to delete cache file from disk, returning False if locked or failing."""
        try:
            await asyncio.to_thread(file_p.unlink, missing_ok=True)
            return True
        except Exception as unl_err:
            logger.debug("Skipping DB deletion for locked cache file %s: %s", file_p, unl_err)
            return False

    async def prune(
        self,
        max_mb: int | None = None,
        max_entries: int | None = None,
    ) -> int:
        """
        Performs LRU pruning of cache files when limits are exceeded.
        Drains up to 10 batches of 200 entries to satisfy limits under burst writes.
        Verifies disk removal prior to database deletion to prevent orphaned ghost files.
        Only deletes cache_dir/{cache_key}.wav. A stored absolute path from before
        the project directory moved is not unlinked, including when that file is gone.
        Returns number of pruned entries.
        """
        limit_mb = max_mb or self.max_cache_mb
        limit_entries = max_entries or self.max_entries
        limit_bytes = limit_mb * 1024 * 1024

        try:
            await self._flush_dirty_touches()
        except Exception as exc:
            logger.debug("Failed flushing dirty touches during prune: %s", exc)

        async with self._write_lock:
            pruned_count = 0
            try:
                async with get_db(self.db_path) as conn:
                    stats = await crud.get_tts_cache_stats(conn)
                    total_bytes = stats["total_size_bytes"]
                    total_files = stats["total_files"]

                    async with self._lock:
                        self._disk_bytes_total = total_bytes
                        self._disk_files_total = total_files
                        self._stats_initialized = True

                    if total_bytes <= limit_bytes and total_files <= limit_entries:
                        return 0

                    target_bytes = int(limit_bytes * 0.8)
                    target_files = int(limit_entries * 0.8)
                    cache_root = self.cache_dir.resolve()

                    for _ in range(10):
                        if total_bytes <= target_bytes and total_files <= target_files:
                            break
                        oldest_entries = await crud.get_oldest_tts_cache_entries(conn, limit=200)
                        if not oldest_entries:
                            break
                        evicted_keys: list[str] = []
                        for entry in oldest_entries:
                            if total_bytes <= target_bytes and total_files <= target_files:
                                break

                            # put/get use this path. entry.file_path may still point
                            # at the cache directory from before the project was moved.
                            cache_file = self.cache_dir / f"{entry.cache_key}.wav"
                            try:
                                cache_file.resolve().relative_to(cache_root)
                            except (OSError, ValueError):
                                continue
                            unlink_ok = await self._try_unlink_cache_file(cache_file)
                            if unlink_ok:
                                evicted_keys.append(entry.cache_key)
                                total_bytes -= entry.file_size
                                total_files -= 1
                        if not evicted_keys:
                            break
                        placeholders = ",".join("?" for _ in evicted_keys)
                        async with immediate_transaction(conn):
                            await conn.execute(
                                f"DELETE FROM tts_cache_entries WHERE cache_key IN ({placeholders});",
                                evicted_keys,
                            )
                        async with self._lock:
                            for evicted_key in evicted_keys:
                                self._mem_cache_discard(evicted_key)
                                self._failed_reads.pop(evicted_key, None)
                        pruned_count += len(evicted_keys)

                    async with self._lock:
                        self._disk_bytes_total = max(total_bytes, 0)
                        self._disk_files_total = max(total_files, 0)
            except Exception as e:
                if "no such table" in str(e).lower():
                    return 0
                raise

            if pruned_count > 0:
                logger.info("Pruned %d oldest TTS cache entries from disk.", pruned_count)
            return pruned_count

    async def clear(self) -> tuple[int, float]:
        """
        Clears all cache files in audio/cache/ and purges SQLite metadata.
        Guarded by _write_lock to serialize against concurrent put() and prune() operations.
        Returns (count_deleted, freed_mb).
        """
        async with self._write_lock:
            def _scan_and_delete() -> tuple[int, int]:
                freed = 0
                count = 0
                if self.cache_dir.exists():
                    for f in list(self.cache_dir.iterdir()):
                        if f.is_file():
                            try:
                                s = f.stat().st_size
                                f.unlink(missing_ok=True)
                                freed += s
                                count += 1
                            except FileNotFoundError:
                                pass
                            except Exception as e:
                                logger.warning("Failed to delete cache file %s: %s", f, e)
                return freed, count

            freed_bytes, deleted_count = await asyncio.to_thread(_scan_and_delete)

            try:
                async with get_db(self.db_path) as conn:
                    await crud.clear_all_tts_cache_entries(conn)
            except Exception as exc:
                logger.debug("Failed to clear database cache entries: %s", exc)

            async with self._lock:
                self._mem_cache.clear()
                self._failed_reads.clear()
                self._mem_bytes_total = 0
                self._touch_throttle.clear()
                self._dirty_touches.clear()
                self._disk_bytes_total = 0
                self._disk_files_total = 0
                self._stats_initialized = True
                self._hits = 0
                self._misses = 0

            freed_mb = round(freed_bytes / (1024 * 1024), 2)
            logger.info("Cleared TTS cache: deleted %d files, freed %.2f MB", deleted_count, freed_mb)
            return deleted_count, freed_mb

    async def get_stats(self) -> dict[str, Any]:
        """Returns comprehensive TTS cache statistics."""
        try:
            await self._flush_dirty_touches()
        except Exception as exc:
            logger.debug("Failed flushing dirty touches during get_stats: %s", exc)

        try:
            async with get_db(self.db_path) as conn:
                db_stats = await crud.get_tts_cache_stats(conn)
                async with self._lock:
                    self._disk_bytes_total = db_stats["total_size_bytes"]
                    self._disk_files_total = db_stats["total_files"]
                    self._stats_initialized = True
        except Exception as exc:
            logger.debug("Failed querying cache stats from database: %s", exc)
            db_stats = {"total_files": 0, "total_size_bytes": 0, "total_size_mb": 0.0, "total_hits": 0}

        total_files = db_stats["total_files"]
        total_size_bytes = db_stats["total_size_bytes"]
        total_size_mb = db_stats["total_size_mb"]
        db_hits = db_stats["total_hits"]

        # self._hits counts memory-tier and disk hits together; report it alongside the DB-recorded hits
        hit_rate = self._hits / (self._hits + self._misses) if (self._hits + self._misses) > 0 else 0.0
        # Estimated computation saved: average 1.5s GPU inference time per cache hit
        estimated_saved_seconds = round(self._hits * 1.5, 2)

        return {
            "total_files": total_files,
            "total_size_bytes": total_size_bytes,
            "total_size_mb": total_size_mb,
            "total_hits": self._hits,
            "total_misses": self._misses,
            "hit_rate_percent": round(hit_rate * 100.0, 2),
            "memory_hits": self._hits,
            "db_hits": db_hits,
            "estimated_saved_seconds": estimated_saved_seconds,
        }


# Singleton accessor
_tts_cache_manager_instance: TtsCacheManager | None = None
_tts_cache_managers: dict[tuple[str, str], TtsCacheManager] = {}


def get_tts_cache_manager(
    cache_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> TtsCacheManager:
    """Share a manager only within the same database and audio directory."""
    global _tts_cache_manager_instance
    if cache_dir is None and db_path is None and _tts_cache_manager_instance is not None:
        return _tts_cache_manager_instance
    settings = get_settings()
    key = (database_scope(db_path or get_database_path()),
           database_scope(cache_dir or settings.audio_dir / "cache"))
    primary = _tts_cache_manager_instance
    if primary is not None and key == (database_scope(primary.db_path), database_scope(primary.cache_dir)):
        _tts_cache_managers[key] = primary
    if key not in _tts_cache_managers:
        _tts_cache_managers[key] = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    manager = _tts_cache_managers[key]
    default_key = (database_scope(get_database_path()), database_scope(settings.audio_dir / "cache"))
    if _tts_cache_manager_instance is None and key == default_key:
        _tts_cache_manager_instance = manager
    return manager


async def close_tts_cache_managers() -> None:
    """Flush all app-owned caches, including scopes other than the primary one."""
    managers = set(_tts_cache_managers.values())
    if _tts_cache_manager_instance is not None:
        managers.add(_tts_cache_manager_instance)
    try:
        for manager in managers:
            await manager.aclose()
    finally:
        reset_tts_cache_manager()


def reset_tts_cache_manager() -> None:
    """Resets the singleton for test isolation."""
    global _tts_cache_manager_instance
    _tts_cache_manager_instance = None
    _tts_cache_managers.clear()
