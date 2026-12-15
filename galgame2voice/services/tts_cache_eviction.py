"""
Eviction, retention, metadata persistence, and disk-cleanup helpers for TtsCacheManager.
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.tts_cache_key import _MAX_FAILED_READS, _STATS_UNKNOWN

logger = logging.getLogger("galgame2voice.services.tts_cache_manager")


def mem_cache_store(manager: Any, cache_key: str, audio_bytes: bytes) -> None:
    """Stores audio bytes in the in-memory LRU cache, evicting oldest entries if over budget."""
    manager._mem_cache_discard(cache_key)
    if len(audio_bytes) > manager.max_mem_bytes or manager.max_mem_entries <= 0:
        return
    manager._mem_cache[cache_key] = audio_bytes
    manager._mem_bytes_total += len(audio_bytes)
    manager._mem_cache.move_to_end(cache_key)
    while manager._mem_cache and (
        len(manager._mem_cache) > manager.max_mem_entries
        or manager._mem_bytes_total > manager.max_mem_bytes
    ):
        _, evicted = manager._mem_cache.popitem(last=False)
        manager._mem_bytes_total -= len(evicted)


async def remember_failed_read(
    manager: Any,
    cache_key: str,
    file_path: Path,
    revision: tuple[int, ...],
    *,
    short_read: bool = False,
) -> None:
    """Records a failed disk read revision so corrupted files are not repeatedly served."""
    async with manager._write_lock:
        try:
            current = await asyncio.to_thread(file_path.stat)
        except OSError:
            return
        current_revision = manager._file_revision(current)
        if current_revision != revision:
            if not (short_read and revision[1] and current_revision[:2] == revision[:2]
                    and current_revision[2] < revision[2]):
                return
            revision = current_revision
        async with manager._lock:
            manager._mem_cache_discard(cache_key)
            manager._failed_reads[cache_key] = revision
            manager._failed_reads.move_to_end(cache_key)
            while len(manager._failed_reads) > _MAX_FAILED_READS:
                manager._failed_reads.popitem(last=False)


def update_disk_stats_after_write(manager: Any, file_size: int, prev_file_size: int | None) -> None:
    """Updates in-memory disk cache size delta after writing an entry."""
    if prev_file_size is _STATS_UNKNOWN:
        manager._disk_bytes_total = None
        manager._disk_files_total = None
        manager._stats_initialized = False
    elif manager._disk_bytes_total is not None:
        delta = file_size - (prev_file_size or 0)
        manager._disk_bytes_total += delta
        if prev_file_size is None:
            manager._disk_files_total = (manager._disk_files_total or 0) + 1


async def flush_dirty_touches(manager: Any) -> None:
    """Flushes accumulated dirty touches to the database in a single batch transaction."""
    async with manager._lock:
        if not manager._dirty_touches:
            return
        touches = manager._dirty_touches
        manager._dirty_touches = {}

    try:
        loop = asyncio.get_running_loop()
        if not loop.is_running() or loop.is_closed():
            return
        async with get_db(manager.db_path) as conn:
            await crud.batch_touch_tts_cache_entries(conn, touches)
    except Exception as exc:
        logger.debug("Non-critical: could not batch touch tts_cache_entries: %s", exc)
        async with manager._lock:
            for k, v in touches.items():
                manager._dirty_touches[k] = manager._dirty_touches.get(k, 0) + v


async def persist_cache_metadata(
    manager: Any,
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
            async with get_db(manager.db_path) as conn:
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
                    await init_db(manager.db_path)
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


async def put_cache_entry(
    manager: Any,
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

    file_path = manager.cache_dir / f"{cache_key}.wav"

    async with manager._write_lock:
        prev_file_size: int | None = _STATS_UNKNOWN
        try:
            async with get_db(manager.db_path) as _conn:
                _prev = await crud.get_tts_cache_entry(_conn, cache_key)
                prev_file_size = _prev.file_size if _prev is not None else None
        except Exception as exc:
            logger.debug("Could not read previous cache entry for %s: %r", cache_key, exc)

        try:
            await asyncio.to_thread(manager._write_audio_file_sync, file_path, audio_bytes)
            file_size = len(audio_bytes)
            url_path = f"/audio/cache/{cache_key}.wav"

            await manager._persist_cache_metadata(
                cache_key=cache_key,
                text=text,
                clean_text=clean_text,
                voice_profile_id=voice_profile_id,
                params_hash=params_hash,
                file_path=file_path,
                file_size=file_size,
                duration_ms=duration_ms,
            )

            async with manager._lock:
                manager._failed_reads.pop(cache_key, None)
                manager._mem_cache_store(cache_key, audio_bytes)
                manager._update_disk_stats_after_write(file_size, prev_file_size)
        except Exception:
            async with manager._lock:
                manager._mem_cache_discard(cache_key)
            raise

    limit_bytes = manager.max_cache_mb * 1024 * 1024
    limit_entries = manager.max_entries

    should_prune = (
        not manager._stats_initialized
        or manager._disk_bytes_total is None
        or manager._disk_bytes_total > limit_bytes
        or (manager._disk_files_total is not None and manager._disk_files_total > limit_entries)
    )

    if should_prune:
        manager._spawn_background(manager._check_and_prune())

    return url_path, file_path, file_size


async def try_unlink_cache_file(file_p: Path) -> bool:
    """Attempts to delete cache file from disk, returning False if locked or failing."""
    try:
        await asyncio.to_thread(file_p.unlink, missing_ok=True)
        return True
    except Exception as unl_err:
        logger.debug("Skipping DB deletion for locked cache file %s: %s", file_p, unl_err)
        return False


async def check_and_prune_cache(manager: Any) -> None:
    """Asynchronously checks if capacity thresholds are exceeded and prunes LRU entries.
    Guarded by _prune_lock to coalesce redundant triggers and prevent concurrent stampedes."""
    if manager._prune_lock.locked():
        return
    async with manager._prune_lock:
        try:
            await manager.prune(
                max_mb=manager.max_cache_mb,
                max_entries=manager.max_entries,
            )
        except Exception as exc:
            logger.debug("Error during automatic cache pruning: %s", exc)


async def prune_cache_entries(
    manager: Any,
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
    limit_mb = max_mb or manager.max_cache_mb
    limit_entries = max_entries or manager.max_entries
    limit_bytes = limit_mb * 1024 * 1024

    try:
        await manager._flush_dirty_touches()
    except Exception as exc:
        logger.debug("Failed flushing dirty touches during prune: %s", exc)

    async with manager._write_lock:
        pruned_count = 0
        try:
            async with get_db(manager.db_path) as conn:
                stats = await crud.get_tts_cache_stats(conn)
                total_bytes = stats["total_size_bytes"]
                total_files = stats["total_files"]

                async with manager._lock:
                    manager._disk_bytes_total = total_bytes
                    manager._disk_files_total = total_files
                    manager._stats_initialized = True

                if total_bytes <= limit_bytes and total_files <= limit_entries:
                    return 0

                target_bytes = int(limit_bytes * 0.8)
                target_files = int(limit_entries * 0.8)
                cache_root = manager.cache_dir.resolve()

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
                        cache_file = manager.cache_dir / f"{entry.cache_key}.wav"
                        try:
                            cache_file.resolve().relative_to(cache_root)
                        except (OSError, ValueError):
                            continue
                        unlink_ok = await manager._try_unlink_cache_file(cache_file)
                        if unlink_ok:
                            evicted_keys.append(entry.cache_key)
                            total_bytes -= entry.file_size
                            total_files -= 1
                    if not evicted_keys:
                        break
                    placeholders = ",".join("?" for _ in evicted_keys)
                    from galgame2voice.services import tts_cache_manager as _tcm
                    async with _tcm.immediate_transaction(conn):
                        await conn.execute(
                            f"DELETE FROM tts_cache_entries WHERE cache_key IN ({placeholders});",
                            evicted_keys,
                        )
                    async with manager._lock:
                        for evicted_key in evicted_keys:
                            manager._mem_cache_discard(evicted_key)
                            manager._failed_reads.pop(evicted_key, None)
                    pruned_count += len(evicted_keys)

                async with manager._lock:
                    manager._disk_bytes_total = max(total_bytes, 0)
                    manager._disk_files_total = max(total_files, 0)
        except Exception as e:
            if "no such table" in str(e).lower():
                return 0
            raise

        if pruned_count > 0:
            logger.info("Pruned %d oldest TTS cache entries from disk.", pruned_count)
        return pruned_count


async def clear_cache_files(manager: Any) -> tuple[int, float]:
    """
    Clears all cache files in audio/cache/ and purges SQLite metadata.
    Guarded by _write_lock to serialize against concurrent put() and prune() operations.
    Returns (count_deleted, freed_mb).
    """
    async with manager._write_lock:
        def _scan_and_delete() -> tuple[int, int]:
            freed = 0
            count = 0
            if manager.cache_dir.exists():
                for f in list(manager.cache_dir.iterdir()):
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
            async with get_db(manager.db_path) as conn:
                await crud.clear_all_tts_cache_entries(conn)
        except Exception as exc:
            logger.debug("Failed to clear database cache entries: %s", exc)

        async with manager._lock:
            manager._mem_cache.clear()
            manager._failed_reads.clear()
            manager._mem_bytes_total = 0
            manager._touch_throttle.clear()
            manager._dirty_touches.clear()
            manager._disk_bytes_total = 0
            manager._disk_files_total = 0
            manager._stats_initialized = True
            manager._hits = 0
            manager._misses = 0

        freed_mb = round(freed_bytes / (1024 * 1024), 2)
        logger.info("Cleared TTS cache: deleted %d files, freed %.2f MB", deleted_count, freed_mb)
        return deleted_count, freed_mb


async def get_cache_stats(manager: Any) -> dict[str, Any]:
    """Returns comprehensive TTS cache statistics."""
    try:
        await manager._flush_dirty_touches()
    except Exception as exc:
        logger.debug("Failed flushing dirty touches during get_stats: %s", exc)

    try:
        async with get_db(manager.db_path) as conn:
            db_stats = await crud.get_tts_cache_stats(conn)
            async with manager._lock:
                manager._disk_bytes_total = db_stats["total_size_bytes"]
                manager._disk_files_total = db_stats["total_files"]
                manager._stats_initialized = True
    except Exception as exc:
        logger.debug("Failed querying cache stats from database: %s", exc)
        db_stats = {"total_files": 0, "total_size_bytes": 0, "total_size_mb": 0.0, "total_hits": 0}

    total_files = db_stats["total_files"]
    total_size_bytes = db_stats["total_size_bytes"]
    total_size_mb = db_stats["total_size_mb"]
    db_hits = db_stats["total_hits"]

    # manager._hits counts memory-tier and disk hits together; report it alongside the DB-recorded hits
    hit_rate = manager._hits / (manager._hits + manager._misses) if (manager._hits + manager._misses) > 0 else 0.0
    # Estimated computation saved: average 1.5s GPU inference time per cache hit
    estimated_saved_seconds = round(manager._hits * 1.5, 2)

    return {
        "total_files": total_files,
        "total_size_bytes": total_size_bytes,
        "total_size_mb": total_size_mb,
        "total_hits": manager._hits,
        "total_misses": manager._misses,
        "hit_rate_percent": round(hit_rate * 100.0, 2),
        "memory_hits": manager._hits,
        "db_hits": db_hits,
        "estimated_saved_seconds": estimated_saved_seconds,
    }
