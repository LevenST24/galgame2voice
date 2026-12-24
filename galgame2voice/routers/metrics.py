"""
TTS Persistent Audio Cache API Router for galgame2voice.
Provides endpoints for inspecting cache statistics and clearing cached audio files.
"""

import logging
from typing import Annotated, Any
from fastapi import APIRouter, Query

from galgame2voice.database import crud
from galgame2voice.database.models import CacheStatsResponse
from galgame2voice.database.session import get_db
from galgame2voice.services.tts_cache_manager import get_tts_cache_manager

logger = logging.getLogger("galgame2voice.routers.metrics")

router = APIRouter(tags=["Metrics & Cache"])


@router.get("/api/metrics/chat", summary="How much was chatted lately and how fast the replies began")
async def get_chat_metrics(utc_offset_minutes: Annotated[int, Query(ge=-900, le=900)] = 0) -> dict[str, Any]:
    async with get_db() as conn:
        return await crud.summarize_token_metrics(conn, utc_offset_minutes)


@router.get(
    "/api/cache/stats",
    response_model=CacheStatsResponse,
    summary="Get TTS Persistent Cache Statistics",
    description="Returns current disk usage, entry count, hits, misses, and hit rate percentage.",
)
async def get_cache_stats() -> CacheStatsResponse:
    cache_mgr = get_tts_cache_manager()
    stats = await cache_mgr.get_stats()
    # Keep the dashboard-facing alias in sync; the frontend reads total_entries.
    stats["total_entries"] = stats.get("total_files", 0)
    return CacheStatsResponse(**stats)


@router.post(
    "/api/cache/clear",
    summary="Clear TTS Persistent Audio Cache",
    description="Deletes all cached audio files in audio/cache/ and purges SQLite metadata.",
)
async def clear_cache() -> dict[str, Any]:
    cache_mgr = get_tts_cache_manager()
    deleted_files, freed_mb = await cache_mgr.clear()
    return {
        "status": "cleared",
        "deleted_files": deleted_files,
        "freed_mb": freed_mb,
    }
