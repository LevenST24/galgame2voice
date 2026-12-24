"""Takes the pictures the player shows the character in a chat, and the photos of 「相册」."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request

from galgame2voice.services.pictures import MAX_PICTURE_BYTES, add_to_album, list_album, remove_from_album, save_picture

router = APIRouter(prefix="/api/chat/pictures", tags=["chat"])
album_router = APIRouter(prefix="/api/album", tags=["album"])


async def _store_sent(request: Request, store: Callable[[bytes], str]) -> dict[str, str]:
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_PICTURE_BYTES:
            raise HTTPException(413, "这张图片太大了，请换一张。")
    try:
        return {"name": await asyncio.to_thread(store, bytes(data))}
    except ValueError as exc:
        raise HTTPException(415, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(507, "图片没有存下来，请检查磁盘空间后再试。") from exc


@router.post("", summary="Store a picture for the next message")
async def add_picture(request: Request) -> dict[str, str]:
    return await _store_sent(request, save_picture)


@album_router.post("", summary="Keep a photo of the stage")
async def add_photo(request: Request) -> dict[str, str]:
    return await _store_sent(request, add_to_album)


@album_router.get("", summary="List the photos, the newest first")
async def get_album() -> dict[str, Any]:
    return {"photos": await asyncio.to_thread(list_album)}


@album_router.delete("/{name}", summary="Delete a photo")
async def delete_photo(name: str) -> dict[str, str]:
    try:
        await asyncio.to_thread(remove_from_album, name)
    except OSError as exc:
        raise HTTPException(409, "图片正在被别的程序使用，请稍后再试。") from exc
    return {"status": "ok"}
