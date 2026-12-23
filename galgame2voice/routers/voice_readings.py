"""The player's own word readings for Japanese voice lines."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db
from galgame2voice.services.voice_readings import as_items, load_voice_readings, save_voice_readings

router = APIRouter()


class VoiceReading(BaseModel):
    written: str = Field(default="", max_length=200)
    reading: str = Field(default="", max_length=200)


class VoiceReadingsUpdate(BaseModel):
    readings: list[VoiceReading] = Field(max_length=200)


@router.get("/readings", summary="List Custom Word Readings")
async def get_voice_readings() -> dict[str, Any]:
    async with get_db(get_settings().db_path) as conn:
        return {"readings": as_items(await load_voice_readings(conn))}


@router.put("/readings", summary="Replace Custom Word Readings")
async def put_voice_readings(req: VoiceReadingsUpdate) -> dict[str, Any]:
    async with get_db(get_settings().db_path) as conn:
        try:
            saved = await save_voice_readings(conn, [(item.written, item.reading) for item in req.readings])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"readings": as_items(saved)}
