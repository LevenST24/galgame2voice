"""The player's own background music: files in ``audio/music``, played by the browser."""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request

from galgame2voice.config import get_settings

router = APIRouter(prefix="/api/music", tags=["music"])

MUSIC_DIR = "music"
MUSIC_SUFFIXES = {".mp3", ".ogg", ".opus", ".m4a", ".aac", ".flac", ".wav"}
MAX_TRACK_BYTES = 100 * 1024 * 1024
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_DEVICE = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.IGNORECASE)


def _folder() -> Path:
    return get_settings().audio_dir / MUSIC_DIR


def _safe_name(name: str) -> str:
    """A file name every system takes, or a 4xx that says what is wrong."""
    raw = Path(_UNSAFE.sub("_", name))
    if raw.suffix.lower() not in MUSIC_SUFFIXES:
        raise HTTPException(415, "不支持这种文件，请选 mp3、ogg、m4a、flac 或 wav 音乐。")
    # Most systems take 255 bytes for a name; a Chinese character is three.
    stem = raw.stem.strip(" .").encode()[:200].decode(errors="ignore").strip(" .") or "音乐"
    if _DEVICE.match(stem):
        stem = f"_{stem}"
    return stem + raw.suffix.lower()


def _list_tracks() -> list[dict[str, str]]:
    try:
        files = [file for file in _folder().iterdir() if file.suffix.lower() in MUSIC_SUFFIXES and file.is_file()]
    except OSError:
        return []
    return [
        {"name": file.name, "title": file.stem, "url": f"/audio/{MUSIC_DIR}/{quote(file.name)}"}
        for file in sorted(files, key=lambda file: file.name.lower())
    ]


@router.get("", summary="List the player's background music")
async def list_music() -> dict[str, Any]:
    return {"tracks": await asyncio.to_thread(_list_tracks)}


@router.put("/{name}", summary="Add a music file")
async def add_music(name: str, request: Request) -> dict[str, Any]:
    safe = _safe_name(name)
    folder = _folder()
    part = folder / f".{uuid.uuid4().hex}.part"
    size = 0
    try:
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        with part.open("wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_TRACK_BYTES:
                    raise HTTPException(413, "这首音乐超过 100 MB，请换小一点的文件。")
                await asyncio.to_thread(out.write, chunk)
        if not size:
            raise HTTPException(400, "这个文件是空的。")
        await asyncio.to_thread(part.replace, folder / safe)
    except OSError as exc:
        raise HTTPException(507, "音乐没有存下来，请检查磁盘空间，或这首歌是不是正在播放。") from exc
    finally:
        part.unlink(missing_ok=True)
    return {"name": safe}


@router.delete("/{name}", summary="Remove a music file")
async def remove_music(name: str) -> dict[str, Any]:
    if any(track["name"] == name for track in await asyncio.to_thread(_list_tracks)):
        try:
            await asyncio.to_thread((_folder() / name).unlink, missing_ok=True)
        except OSError as exc:
            raise HTTPException(409, "这首音乐正被占用，没有移除，请稍后再试。") from exc
    return {"status": "ok"}
