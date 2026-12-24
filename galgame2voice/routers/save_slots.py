"""「存档」 and 「读档」."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from fastapi import Path as PathParam
from pydantic import BaseModel, Field

from galgame2voice.database.session import get_database_path, get_db
from galgame2voice.routers.chat_schemas import SESSION_ID_MAX_LENGTH
from galgame2voice.services.save_slots import (
    SaveGoneError,
    SaveSlotError,
    count_saves,
    delete_save,
    list_saves,
    load_save,
    save_chat,
)

router = APIRouter(prefix="/api/saves", tags=["saves"])

SaveId = Annotated[int, PathParam(ge=1)]


class SaveRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=SESSION_ID_MAX_LENGTH)
    picture: str = Field(
        default="", max_length=200_000, pattern=r"^(data:image/jpeg;base64,[A-Za-z0-9+/]+={0,2})?$",
        description="A small picture of the stage",
    )


@router.get("", summary="List saved moments")
async def get_saves() -> dict[str, Any]:
    async with get_db(get_database_path()) as conn:
        return {"saves": await list_saves(conn)}


@router.get("/count", summary="Whether there is anything to load, without the pictures")
async def get_count() -> dict[str, int]:
    async with get_db(get_database_path()) as conn:
        return {"count": await count_saves(conn)}


@router.post("", summary="Save a chat as it is now")
async def post_save(req: SaveRequest) -> dict[str, Any]:
    async with get_db(get_database_path()) as conn:
        try:
            return {"status": "ok", "id": await save_chat(conn, req.session_id, req.picture)}
        except SaveSlotError as exc:
            raise HTTPException(409, str(exc)) from None


@router.post("/{save_id}/load", summary="Open a saved moment as a new chat")
async def post_load(save_id: SaveId) -> dict[str, Any]:
    async with get_db(get_database_path()) as conn:
        try:
            return {"status": "ok", **await load_save(conn, save_id)}
        except SaveGoneError:
            raise HTTPException(404, "这个存档已经删掉了。") from None
        except SaveSlotError as exc:
            raise HTTPException(409, str(exc)) from None


@router.delete("/{save_id}", summary="Delete a saved moment")
async def remove_save(save_id: SaveId) -> dict[str, Any]:
    async with get_db(get_database_path()) as conn:
        await delete_save(conn, save_id)
    return {"status": "ok"}
