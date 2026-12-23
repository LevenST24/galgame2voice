"""Starred lines, across every chat."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from fastapi import Path as PathParam

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_database_path, get_db
from galgame2voice.services.saved_lines import WHOLE_REPLY, LineGoneError, list_lines, remove_line, save_line

router = APIRouter(prefix="/api/saved-lines", tags=["saved-lines"])

MessageId = Annotated[int, PathParam(ge=1)]
LineIndex = Annotated[int, PathParam(ge=WHOLE_REPLY)]


@router.get("", summary="List starred lines")
async def get_saved_lines() -> dict[str, Any]:
    async with get_db(get_database_path()) as conn:
        return {"lines": await list_lines(conn, get_settings().audio_dir)}


@router.put("/{message_id}/{line_index}", summary="Star a line and keep its voice")
async def put_saved_line(message_id: MessageId, line_index: LineIndex) -> dict[str, Any]:
    async with get_db(get_database_path()) as conn:
        try:
            await save_line(conn, get_settings().audio_dir, message_id, line_index)
        except LineGoneError:
            raise HTTPException(404, "这句台词已经不在聊天记录里，没有收藏。") from None
    return {"status": "ok"}


@router.delete("/{message_id}/{line_index}", summary="Take the star off a line")
async def delete_saved_line(message_id: MessageId, line_index: LineIndex) -> dict[str, Any]:
    async with get_db(get_database_path()) as conn:
        await remove_line(conn, get_settings().audio_dir, message_id, line_index)
    return {"status": "ok"}
