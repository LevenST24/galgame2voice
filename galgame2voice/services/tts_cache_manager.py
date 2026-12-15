"""
Persistent TTS Offline Audio Cache Manager for galgame2voice.
Provides deterministic SHA256 canonical hashing, sub-50ms cache hits,
SQLite metadata indexing, and automatic LRU capacity pruning.
"""

import asyncio
import logging
import os
import stat
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, AsyncGenerator

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_database_path, immediate_transaction  # noqa: F401
from galgame2voice.services.tts_cache_eviction import (
    check_and_prune_cache,
    clear_cache_files,
    flush_dirty_touches,
    get_cache_stats,
    mem_cache_store,
    persist_cache_metadata,
    prune_cache_entries,
    put_cache_entry,
    remember_failed_read,
    try_unlink_cache_file,
    update_disk_stats_after_write,
)
from galgame2voice.services.gpt_sovits_client import (
    normalize_japanese_for_tts,
)
from galgame2voice.utils.async_tasks import drain_background_tasks

from galgame2voice.services.audio_identity import database_scope
from galgame2voice.services.tts_cache_key import (
    _CACHE_KEY_VERSION,  # noqa: F401
    _DISK_STREAM_READ_BYTES,
    CachedAudioReadError,
    _build_canonical_params_dict,  # noqa: F401
    _cached_wav_intact_sync,
    _extract_voice_profile_cache_fields,  # noqa: F401
    _get_prof_val,  # noqa: F401
    _is_corrupt_cached_wav,  # noqa: F401
    _write_audio_file_sync,
    compute_tts_cache_key,
)

logger = logging.getLogger("galgame2voice.services.tts_cache_manager")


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
        mem_cache_store(self, cache_key, audio_bytes)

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
        await remember_failed_read(self, cache_key, file_path, revision, short_read=short_read)

    def _update_disk_stats_after_write(self, file_size: int, prev_file_size: int | None) -> None:
        """Updates in-memory disk cache size delta after writing an entry."""
        update_disk_stats_after_write(self, file_size, prev_file_size)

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
        await flush_dirty_touches(self)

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
        return compute_tts_cache_key(
            text,
            options,
            voice_profile,
            db_path=self.db_path,
            normalize_fn=normalize_japanese_for_tts,
        )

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

    _write_audio_file_sync = staticmethod(_write_audio_file_sync)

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
        await persist_cache_metadata(
            self,
            cache_key=cache_key,
            text=text,
            clean_text=clean_text,
            voice_profile_id=voice_profile_id,
            params_hash=params_hash,
            file_path=file_path,
            file_size=file_size,
            duration_ms=duration_ms,
        )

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
        return await put_cache_entry(
            self,
            cache_key=cache_key,
            text=text,
            clean_text=clean_text,
            voice_profile_id=voice_profile_id,
            params_hash=params_hash,
            audio_bytes=audio_bytes,
            duration_ms=duration_ms,
        )

    async def _check_and_prune(self) -> None:
        """Asynchronously checks if capacity thresholds are exceeded and prunes LRU entries."""
        await check_and_prune_cache(self)

    @staticmethod
    async def _try_unlink_cache_file(file_p: Path) -> bool:
        """Attempts to delete cache file from disk, returning False if locked or failing."""
        return await try_unlink_cache_file(file_p)

    async def prune(
        self,
        max_mb: int | None = None,
        max_entries: int | None = None,
    ) -> int:
        """Performs LRU pruning of cache files when limits are exceeded."""
        return await prune_cache_entries(self, max_mb=max_mb, max_entries=max_entries)

    async def clear(self) -> tuple[int, float]:
        """Clears all cache files in audio/cache/ and purges SQLite metadata."""
        return await clear_cache_files(self)

    async def get_stats(self) -> dict[str, Any]:
        """Returns comprehensive TTS cache statistics."""
        return await get_cache_stats(self)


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
