"""Saves the player's own word readings and puts them into use for every voiced line."""

from __future__ import annotations

import json
import logging
from typing import Any

import aiosqlite

from galgame2voice.utils.custom_readings import clean_readings, set_custom_readings

logger = logging.getLogger("galgame2voice.services.voice_readings")


async def load_voice_readings(conn: aiosqlite.Connection) -> list[tuple[str, str]]:
    """Reads the saved words. A damaged value counts as none, so the voice still works."""
    cursor = await conn.execute("SELECT voice_readings FROM settings WHERE id = 1;")
    row = await cursor.fetchone()
    try:
        return clean_readings((item["written"], item["reading"]) for item in json.loads(row[0] or "[]")) if row else []
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("Saved word readings are damaged and were ignored: %s", exc)
        return []


async def save_voice_readings(conn: aiosqlite.Connection, items: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Checks, saves and applies the words. Raises ValueError with a message for the player."""
    readings = clean_readings(items)
    await conn.execute(
        "UPDATE settings SET voice_readings = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1;",
        (json.dumps(as_items(readings), ensure_ascii=False),),
    )
    await conn.commit()
    set_custom_readings(readings)
    return readings


def as_items(readings: list[tuple[str, str]]) -> list[dict[str, Any]]:
    return [{"written": written, "reading": reading} for written, reading in readings]
