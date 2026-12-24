"""Pictures the player shows the character: files in ``audio/pictures``, named after their content.

「相册」 keeps the photos of 「留影」 in ``audio/album``, named after the time they were taken.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import time
from pathlib import Path

import aiosqlite

from galgame2voice.config import get_settings

logger = logging.getLogger("galgame2voice.services.pictures")

PICTURE_DIR = "pictures"
ALBUM_DIR = "album"
MAX_PICTURE_BYTES = 5 * 1024 * 1024
# How many of the newest messages still carry their picture to the model; each costs about a thousand tokens.
PICTURE_ROWS = 6
_NAME = re.compile(r"[0-9a-f]{32}\.(?:jpg|png|webp)")
_PHOTO_NAME = re.compile(r"(\d{13})-[0-9a-f]{8}\.(?:jpg|png|webp)")
_MEDIA_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
# A picture is saved before its message is sent.
_UNSENT_SECONDS = 24 * 3600


# What the page sends for a picture shown without a word.
PICTURE_ONLY = "（给你看一张照片）"


def with_picture_note(text: str, picture: str | None) -> str:
    """The line as words alone, for wherever the picture itself does not go along."""
    return f"（这句话当时附了一张照片）{text}" if picture and text.strip() != PICTURE_ONLY else text


def picture_folder() -> Path:
    return get_settings().audio_dir / PICTURE_DIR


def picture_suffix(data: bytes) -> str | None:
    """The kind of picture, read from its content."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def save_picture(data: bytes) -> str:
    """Stores a picture and returns its name. The same picture is kept once."""
    return _store(data, picture_folder(), hashlib.sha256(data).hexdigest()[:32])


def _store(data: bytes, folder: Path, stem: str) -> str:
    suffix = picture_suffix(data)
    if suffix is None:
        raise ValueError("只能发 JPG、PNG 或 WebP 图片。")
    folder.mkdir(parents=True, exist_ok=True)
    name = stem + suffix
    part = folder / f"{name}.part"
    part.write_bytes(data)
    part.replace(folder / name)
    return name


def album_folder() -> Path:
    return get_settings().audio_dir / ALBUM_DIR


def add_to_album(data: bytes) -> str:
    return _store(data, album_folder(), f"{int(time.time() * 1000)}-{hashlib.sha256(data).hexdigest()[:8]}")


def list_album() -> list[dict[str, int | str]]:
    """Every photo with the time it was taken (ms), the newest first."""
    folder = album_folder()
    names = (_PHOTO_NAME.fullmatch(file.name) for file in folder.iterdir()) if folder.is_dir() else ()
    return [{"name": m[0], "taken_at": int(m[1])} for m in sorted(filter(None, names), key=lambda m: m[0], reverse=True)]


def remove_from_album(name: str) -> None:
    if _PHOTO_NAME.fullmatch(name):
        (album_folder() / name).unlink(missing_ok=True)


def is_picture_name(name: str) -> bool:
    return _NAME.fullmatch(name) is not None


def picture_path(name: str) -> Path | None:
    """The stored picture, or None when it is gone."""
    path = picture_folder() / name
    return path if is_picture_name(name) and path.is_file() else None


def read_picture(name: str) -> tuple[str, str] | None:
    """The picture's media type and base64 text, or None when it is gone."""
    path = picture_path(name)
    if path is None:
        return None
    try:
        return _MEDIA_TYPES[path.suffix], base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError as exc:
        logger.warning("Could not read picture %s: %s", name, exc)
        return None


async def pictures_in_use(conn: aiosqlite.Connection) -> set[str]:
    cursor = await conn.execute(
        "SELECT picture FROM messages WHERE picture <> '' UNION "
        "SELECT json_extract(m.value, '$.picture') FROM save_slots, json_each(chat_json, '$.messages') m "
        "WHERE json_extract(m.value, '$.picture') <> '';"
    )
    return {row[0] for row in await cursor.fetchall()}


def remove_unused_pictures(folder: Path, used: set[str]) -> int:
    """Deletes pictures whose chat is gone, and ones that were never sent."""
    removed = 0
    if not folder.is_dir():
        return 0
    for file in folder.iterdir():
        try:
            if file.name not in used and file.is_file() and file.stat().st_mtime < time.time() - _UNSENT_SECONDS:
                file.unlink()
                removed += 1
        except OSError as exc:
            logger.debug("Could not remove picture %s: %s", file.name, exc)
    return removed
