"""
TTS Cache metadata and token-metric CRUD operations for SQLite in galgame2voice.
"""

from statistics import median
from typing import Any

import aiosqlite

from galgame2voice.database.models import TtsCacheEntry
from galgame2voice.database.session import immediate_transaction

__all__ = [
    "get_tts_cache_entry",
    "batch_touch_tts_cache_entries",
    "upsert_tts_cache_entry",
    "delete_tts_cache_entry",
    "get_oldest_tts_cache_entries",
    "get_tts_cache_stats",
    "clear_all_tts_cache_entries",
    "insert_token_metric",
    "summarize_token_metrics",
]


async def get_tts_cache_entry(conn: aiosqlite.Connection, cache_key: str) -> TtsCacheEntry | None:
    """Fetches a TTS cache entry record by cache key."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM tts_cache_entries WHERE cache_key = ?;", (cache_key,))
    row = await cursor.fetchone()
    if not row:
        return None
    return TtsCacheEntry(**dict(row))


async def batch_touch_tts_cache_entries(conn: aiosqlite.Connection, touches: dict[str, int]) -> None:
    """Uses an immediate_transaction to batch-update hit counts and last_accessed_at for multiple cache keys in a single transaction."""
    if not touches:
        return
    params = [(count, key) for key, count in touches.items() if count > 0]
    if not params:
        return
    async with immediate_transaction(conn):
        await conn.executemany("""
            UPDATE tts_cache_entries
            SET hit_count = hit_count + ?, last_accessed_at = CURRENT_TIMESTAMP
            WHERE cache_key = ?;
        """, params)


async def upsert_tts_cache_entry(
    conn: aiosqlite.Connection,
    cache_key: str,
    text: str,
    clean_text: str,
    voice_profile_id: int | None,
    params_hash: str,
    file_path: str,
    file_size: int,
    duration_ms: int = 0
) -> TtsCacheEntry:
    """Inserts or updates TTS cache entry metadata."""
    conn.row_factory = aiosqlite.Row
    async with immediate_transaction(conn):
        await conn.execute("""
            INSERT INTO tts_cache_entries (
                cache_key, text, clean_text, voice_profile_id, params_hash,
                file_path, file_size, duration_ms, hit_count, created_at, last_accessed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(cache_key) DO UPDATE SET
                file_path = excluded.file_path,
                file_size = excluded.file_size,
                duration_ms = excluded.duration_ms,
                last_accessed_at = CURRENT_TIMESTAMP;
        """, (cache_key, text, clean_text, voice_profile_id or 1, params_hash, file_path, file_size, duration_ms))
        cursor = await conn.execute("SELECT * FROM tts_cache_entries WHERE cache_key = ?;", (cache_key,))
        row = await cursor.fetchone()
    return TtsCacheEntry(**dict(row))


async def delete_tts_cache_entry(conn: aiosqlite.Connection, cache_key: str) -> bool:
    """Deletes a TTS cache entry record by cache key."""
    async with immediate_transaction(conn):
        cursor = await conn.execute("DELETE FROM tts_cache_entries WHERE cache_key = ?;", (cache_key,))
    return cursor.rowcount > 0


async def get_oldest_tts_cache_entries(conn: aiosqlite.Connection, limit: int = 100) -> list[TtsCacheEntry]:
    """Retrieves oldest TTS cache entries ordered by last_accessed_at."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("""
        SELECT * FROM tts_cache_entries
        ORDER BY last_accessed_at ASC
        LIMIT ?;
    """, (limit,))
    rows = await cursor.fetchall()
    return [TtsCacheEntry(**dict(r)) for r in rows]


async def get_tts_cache_stats(conn: aiosqlite.Connection) -> dict[str, Any]:
    """Returns summary statistics of TTS cache entries."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("""
        SELECT
            COUNT(*) as total_files,
            COALESCE(SUM(file_size), 0) as total_size_bytes,
            COALESCE(SUM(hit_count), 0) as total_hits
        FROM tts_cache_entries;
    """)
    row = await cursor.fetchone()
    if not row:
        return {"total_files": 0, "total_size_bytes": 0, "total_size_mb": 0.0, "total_hits": 0}

    total_files = row["total_files"] or 0
    total_size_bytes = row["total_size_bytes"] or 0
    total_hits = row["total_hits"] or 0
    total_size_mb = round(total_size_bytes / (1024 * 1024), 2)
    return {
        "total_files": total_files,
        "total_size_bytes": total_size_bytes,
        "total_size_mb": total_size_mb,
        "total_hits": total_hits,
    }


async def clear_all_tts_cache_entries(conn: aiosqlite.Connection) -> int:
    """Deletes all TTS cache entries from database."""
    async with immediate_transaction(conn):
        cursor = await conn.execute("DELETE FROM tts_cache_entries;")
    return cursor.rowcount


async def insert_token_metric(
    conn: aiosqlite.Connection,
    session_id: str,
    channel: str,
    provider_id: str,
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    estimated_cost: float,
    ttft_ms: float,
    tts_first_chunk_ms: float,
    total_latency_ms: float,
    tts_cached_chunks: int = 0,
    tts_generated_chunks: int = 0,
    usage_reported: bool = False,
    cached_tokens: int | None = None,
) -> int:
    """Records token usage and latency metrics for a generation turn."""
    total_tokens = prompt_tokens + completion_tokens
    async with immediate_transaction(conn):
        cursor = await conn.execute("""
            INSERT INTO token_usage_metrics (
                session_id, channel, provider_id, model_name, prompt_tokens,
                completion_tokens, total_tokens, estimated_cost, ttft_ms,
                tts_first_chunk_ms, total_latency_ms, tts_cached_chunks, tts_generated_chunks,
                usage_reported, cached_tokens, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP);
        """, (
            session_id, channel, provider_id, model_name, prompt_tokens,
            completion_tokens, total_tokens, estimated_cost, ttft_ms,
            tts_first_chunk_ms, total_latency_ms, tts_cached_chunks, tts_generated_chunks,
            int(usage_reported), cached_tokens,
        ))
        new_id = cursor.lastrowid
    return new_id


async def summarize_token_metrics(conn: aiosqlite.Connection, utc_offset_minutes: int = 0) -> dict[str, Any]:
    """How much was chatted today and in 30 days, and how long the last replies took to begin.

    Medians over the newest replies: one that waited for the voice model to load does not count for all.
    """
    local = f"{utc_offset_minutes:+d} minutes"
    async with conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(date(timestamp, ?1) = date('now', ?1)), 0), COALESCE(SUM(total_tokens), 0), "
        "COALESCE(MIN(usage_reported), 0), SUM(cached_tokens) "
        "FROM token_usage_metrics WHERE timestamp >= datetime('now', '-30 days');", (local,)
    ) as cursor:
        month, today, tokens, reported, cached = await cursor.fetchone()

    async def usual(column: str, condition: str) -> float | None:
        async with conn.execute(
            f"SELECT {column} FROM token_usage_metrics WHERE {column} > 0 AND {condition} ORDER BY id DESC LIMIT 20;"
        ) as cursor:
            values = [row[0] for row in await cursor.fetchall()]
        return round(median(values)) if values else None

    return {
        "replies_today": today, "replies_30_days": month, "tokens_30_days": tokens,
        "tokens_reported": bool(reported), "cached_tokens_30_days": cached,
        "first_text_ms": await usual("ttft_ms", "1"),
        # A voice from the cache says nothing about the engine.
        "first_voice_ms": await usual("tts_first_chunk_ms", "tts_generated_chunks > 0"),
    }
