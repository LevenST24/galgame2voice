"""Takes the pictures the player shows the character in a chat."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request

from galgame2voice.services.pictures import MAX_PICTURE_BYTES, save_picture

router = APIRouter(prefix="/api/chat/pictures", tags=["chat"])


@router.post("", summary="Store a picture for the next message")
async def add_picture(request: Request) -> dict[str, str]:
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_PICTURE_BYTES:
            raise HTTPException(413, "这张图片太大了，请换一张。")
    try:
        return {"name": await asyncio.to_thread(save_picture, bytes(data))}
    except ValueError as exc:
        raise HTTPException(415, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(507, "图片没有存下来，请检查磁盘空间后再试。") from exc
