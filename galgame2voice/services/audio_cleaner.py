"""
Audio Cleaner Service for galgame2voice.
Periodically scans and cleans expired ephemeral synthesized audio files
and LRU cached TTS audio fragments while strictly protecting reference audio files.
"""

import asyncio
from datetime import datetime, timezone
from functools import lru_cache
import logging
import sys
import time
from pathlib import Path
from typing import Any

import aiosqlite

from galgame2voice.database.session import get_db, immediate_transaction
import galgame2voice.database.crud as crud
from galgame2voice.services.audio_artifacts import is_generated_audio_name, is_repair_audio_name
from galgame2voice.services.pictures import PICTURE_DIR, pictures_in_use, remove_unused_pictures

logger = logging.getLogger("galgame2voice.services.audio_cleaner")

# Days a chat voice stays after it was last played, unless the player chose another period
CACHE_RETENTION_DAYS = 7
PURGE_BATCH_SIZE: int = 100
MIN_CLEANUP_INTERVAL_SECONDS = 60
_CACHE_AUDIO_EXTENSIONS = frozenset({".wav", ".ogg", ".mp3", ".opus"})


def _voice_cutoff(db_settings: Any, now: float) -> float:
    """Chat voices last played before this moment are removed; 0 days keeps them all."""
    keep_days = int(getattr(db_settings, "voice_keep_days", CACHE_RETENTION_DAYS))
    return now - keep_days * 86400 if keep_days > 0 else 0.0


def _resolve_get_db() -> Any:
    """Resolves get_db dynamically to maintain 100% compatibility with test suites monkeypatching main.get_db."""
    main_mod = sys.modules.get("galgame2voice.main")
    if main_mod and hasattr(main_mod, "get_db"):
        return main_mod.get_db
    return get_db


def _cache_scan_and_clean(
    cache_dir: Path,
    cutoff: float,
    active_cache_keys: set[str] | None = None,
    protected_audio_names: set[str] | None = None,
) -> tuple[int, list[str]]:
    """
    Removes cached audio files.
    When active_cache_keys is provided:
        The database is the single source of truth for LRU retention.
        Disk scanning is ONLY used to purge orphan audio files (files not present in active_cache_keys)
        that were modified more than 1 hour ago (to prevent race conditions with in-progress writes).
    When active_cache_keys is None:
        Fallback legacy mode: unlinks files where mtime < cutoff.
    """
    cleaned = 0
    unlinked_keys: list[str] = []
    if not cache_dir.is_dir():
        return 0, []

    orphan_threshold = time.time() - 3600  # 1 hour safe buffer

    for f in cache_dir.iterdir():
        if not f.is_file() or f.suffix.lower() not in _CACHE_AUDIO_EXTENSIONS:
            continue
        if f.name.lower() in (protected_audio_names or ()):
            continue
        try:
            if active_cache_keys is not None:
                should_unlink = f.stem not in active_cache_keys and f.stat().st_mtime < orphan_threshold
            else:
                should_unlink = f.stat().st_mtime < cutoff

            if should_unlink:
                f.unlink(missing_ok=True)
                cleaned += 1
                unlinked_keys.append(f.stem)
        except Exception as e:
            logger.debug("Failed to remove cached audio %s: %s", f, e)
    return cleaned, unlinked_keys


def _scan_and_clean(
    audio_dir: Path,
    protected_audio_names: set[str],
    cutoff: float,
    cache_cutoff: float,
    active_cache_keys: set[str] | None = None,
) -> tuple[int, list[str]]:
    """Scans and unlinks expired ephemeral audio files and invokes cache cleanup."""
    cleaned = 0
    if audio_dir.exists():
        for f in audio_dir.iterdir():
            # Strictly protect non-file entries and subdirectories (cache, references)
            if f.is_dir() or f.name.lower() in ("cache", "references"):
                continue
            # Strictly protect reference audio files (*.ogg) and registered voice profile references
            if f.suffix.lower() == ".ogg" or f.name.lower() in protected_audio_names:
                continue
            # Target only audio the app synthesized (chunk_*, full_*, repair_*, voice_*).
            # Any other clip here was put there by the user as a reference and is theirs.
            if f.is_file() and is_generated_audio_name(f.name):
                try:
                    retention_cutoff = cache_cutoff if is_repair_audio_name(f.name) else cutoff
                    if f.stat().st_mtime < retention_cutoff:
                        f.unlink(missing_ok=True)
                        cleaned += 1
                except Exception as e:
                    logger.debug("Failed to remove audio file %s: %s", f, e)
    # TTS 分句缓存按天级保留期清理，防止磁盘无限增长并同步清理数据库记录
    cache_cleaned, unlinked_keys = _cache_scan_and_clean(
        audio_dir / "cache", cache_cutoff, active_cache_keys=active_cache_keys,
        protected_audio_names=protected_audio_names,
    )
    cleaned += cache_cleaned
    return cleaned, unlinked_keys


async def _clean_lru_cache_from_db(
    conn: aiosqlite.Connection, cache_dir: Path, cache_cutoff: float,
    protected_audio_names: set[str] | None = None,
) -> tuple[int, list[str]]:
    """
    Evicts cached TTS entries based on SQLite last_accessed_at (single source of truth for LRU).
    Deletes the underlying audio files and drops the DB records in batches.
    """
    cutoff_iso = datetime.fromtimestamp(cache_cutoff, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    cur = await conn.execute(
        """
        SELECT cache_key, file_path FROM tts_cache_entries
        WHERE last_accessed_at < ?;
        """,
        (cutoff_iso,),
    )
    rows = await cur.fetchall()
    unlinked_keys = await asyncio.to_thread(_unlink_expired_cache_files, cache_dir, rows, protected_audio_names)

    if unlinked_keys:
        async with immediate_transaction(conn):
            for i in range(0, len(unlinked_keys), PURGE_BATCH_SIZE):
                batch = unlinked_keys[i:i + PURGE_BATCH_SIZE]
                placeholders = ",".join(["?"] * len(batch))
                await conn.execute(
                    f"DELETE FROM tts_cache_entries WHERE cache_key IN ({placeholders});",
                    batch,
                )
    return len(unlinked_keys), unlinked_keys


def _unlink_expired_cache_files(cache_dir: Path, rows: list, protected_audio_names: set[str] | None = None) -> list[str]:
    """Run disk work off the event loop and retain failed entries for the next cycle.

    put/get read cache_dir/{cache_key}.wav. An absolute file_path from before the
    project directory moved fails the cache-root check; that row deletes the live
    file instead, and never a file that still exists outside the current cache.
    A live file that is locked stays indexed for the next cycle.
    """
    unlinked_keys: list[str] = []
    cache_root = cache_dir.resolve()
    protected = protected_audio_names or ()
    for r in rows:
        key = r[0]
        raw_path = r[1]
        f = Path(raw_path) if raw_path else (cache_dir / f"{key}.wav")
        if not f.is_absolute():
            f = cache_dir / f.name
        try:
            try:
                f.resolve().relative_to(cache_root)
            except ValueError:
                f = cache_dir / f"{key}.wav"
            if f.name.lower() in protected:
                continue
            f.resolve().relative_to(cache_root)
            f.unlink(missing_ok=True)
        except (OSError, ValueError) as e:
            logger.warning("Preserved cache entry %s: cannot safely remove %s: %s", key, f, e)
            continue
        unlinked_keys.append(key)
    return unlinked_keys


async def _fetch_protected_audio_names(conn: aiosqlite.Connection) -> set[str]:
    """Queries voice_profiles to protect active reference audio files from cleanup."""
    protected: set[str] = set()
    cur = await conn.execute("SELECT ref_audio_path FROM voice_profiles;")
    rows = await cur.fetchall()
    for r in rows:
        if r and r[0]:
            protected.add(Path(r[0]).name.lower())
    return protected


async def _purge_unlinked_cache_entries(conn: aiosqlite.Connection, unlinked_keys: list[str]) -> None:
    """Purges database records for unlinked cache files in batches."""
    if not unlinked_keys:
        return
    async with immediate_transaction(conn):
        for batch_idx in range(0, len(unlinked_keys), PURGE_BATCH_SIZE):
            batch = unlinked_keys[batch_idx:batch_idx + PURGE_BATCH_SIZE]
            placeholders = ",".join(["?"] * len(batch))
            await conn.execute(
                f"DELETE FROM tts_cache_entries WHERE cache_key IN ({placeholders});",
                batch,
            )


async def _flush_pending_cache_touches() -> None:
    """Write buffered cache hits to SQLite so LRU eviction sees clips played seconds ago."""
    from galgame2voice.services import tts_cache_manager as cache_mod

    managers = set(cache_mod._tts_cache_managers.values())
    if cache_mod._tts_cache_manager_instance is not None:
        managers.add(cache_mod._tts_cache_manager_instance)
    for manager in managers:
        try:
            await manager._flush_dirty_touches()
        except Exception as exc:
            logger.debug("Failed flushing cache access times before cleanup: %s", exc)


async def _run_audio_cleanup_cycle(audio_dir: Path) -> None:
    """Executes a single cycle of audio retention and LRU cache eviction."""
    await _flush_pending_cache_touches()
    db_getter = _resolve_get_db()
    protected_audio_names: set[str] = set()
    used_pictures: set[str] | None = None
    active_cache_keys: set[str] | None = None
    db_evicted_count = 0

    try:
        async with db_getter() as conn:
            db_settings = await crud.get_settings_raw(conn)
            protected_audio_names = await _fetch_protected_audio_names(conn)
            used_pictures = await pictures_in_use(conn)

            # Read all protection metadata before performing any deletion. A failed
            # query must never demote registered references or hot clips to orphans.
            cur = await conn.execute("SELECT cache_key FROM tts_cache_entries;")
            rows = await cur.fetchall()
            active_cache_keys = {r[0] for r in rows if r and r[0]}
            cache_cutoff = _voice_cutoff(db_settings, time.time())
            try:
                db_evicted_count, _ = await _clean_lru_cache_from_db(
                    conn, audio_dir / "cache", cache_cutoff, protected_audio_names
                )
            except Exception as lru_err:
                logger.warning("Deferred LRU cache eviction until the next cycle: %s", lru_err)

        retention_minutes = int(getattr(db_settings, "audio_retention_minutes", 30) or 30)
    except Exception as exc:
        logger.warning("Skipped audio cleanup because protection metadata is unavailable; will retry: %s", exc)
        return

    now = time.time()
    cutoff = now - (retention_minutes * 60)
    cache_cutoff = _voice_cutoff(db_settings, now)

    cleaned_count, unlinked_keys = await asyncio.to_thread(
        _scan_and_clean, audio_dir, protected_audio_names, cutoff, cache_cutoff, active_cache_keys
    )
    if used_pictures is not None:
        await asyncio.to_thread(remove_unused_pictures, audio_dir / PICTURE_DIR, used_pictures)
    total_cleaned = cleaned_count + db_evicted_count

    if unlinked_keys:
        try:
            async with db_getter() as conn:
                await _purge_unlinked_cache_entries(conn, unlinked_keys)
        except Exception as db_clean_err:
            logger.debug("Failed to purge tts_cache_entries for unlinked keys: %s", db_clean_err)

    if total_cleaned > 0 or unlinked_keys:
        logger.info("Audio cleanup removed %d expired/orphan audio files.", total_cleaned)
        try:
            from galgame2voice.utils.hardware import release_system_memory
            await asyncio.to_thread(release_system_memory)
        except Exception as mem_err:
            logger.debug("Failed releasing system memory during audio cleanup: %s", mem_err)


@lru_cache(maxsize=8)
def _cleanup_interval_seconds(configured: int) -> int:
    """Seconds between cleanup cycles, never under a minute.

    0 or a negative value made asyncio.sleep return at once, so the loop rescanned
    the audio folder and the database without pause and kept a CPU core busy.
    Cached so the warning appears once per configured value, not every cycle.
    """
    if configured < MIN_CLEANUP_INTERVAL_SECONDS:
        logger.warning(
            "GALGAME2VOICE_AUDIO_CLEANUP_INTERVAL_SECONDS=%s 过小，已按 %d 秒执行音频清理；"
            "清理无法关闭，保留时长请在网页设置中调整。",
            configured,
            MIN_CLEANUP_INTERVAL_SECONDS,
        )
        return MIN_CLEANUP_INTERVAL_SECONDS
    return configured


async def _audio_cleanup_loop(audio_dir: Path, interval_seconds: int) -> None:
    """Periodically removes ephemeral audio files exceeding retention duration while protecting persistent cache.

    The retention duration is re-read from DB settings each cycle so console
    edits to audio_retention_minutes take effect without a restart."""
    from galgame2voice.database.backups import ensure_daily_database_backup
    from galgame2voice.database.session import get_database_path

    logger.info("Started background audio cleanup worker (interval=%d sec)", interval_seconds)
    while True:
        try:
            await asyncio.sleep(_cleanup_interval_seconds(interval_seconds))
            await _run_audio_cleanup_cycle(audio_dir)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Error in audio cleanup loop: %s", exc)
        try:
            # The README promises a daily snapshot; startup alone misses days the app stays open.
            await asyncio.to_thread(ensure_daily_database_backup, Path(get_database_path()))
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Daily database snapshot check failed: %s", exc)

