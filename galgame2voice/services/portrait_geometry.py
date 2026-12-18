"""Image header size readers and geometry validators for portrait manifests."""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any, BinaryIO, TypeGuard

from pydantic import ValidationError

from galgame2voice.schemas.portrait_manifest import (
    CropRectSpec,
    FaceRectSpec,
    HeadAnchorSpec,
)

logger = logging.getLogger(__name__)

_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})


def _is_finite_number(v: Any) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _read_png_size(head: bytes) -> tuple[int, int] | None:
    if len(head) < 24:
        return None
    w = int.from_bytes(head[16:20], "big")
    h = int.from_bytes(head[20:24], "big")
    return (w, h) if w > 0 and h > 0 else None


def _read_webp_size(fh: BinaryIO, chunk: bytes) -> tuple[int, int] | None:
    if chunk == b"VP8 ":
        fh.seek(26)
        buf = fh.read(4)
        if len(buf) == 4:
            w = int.from_bytes(buf[0:2], "little") & 0x3FFF
            h = int.from_bytes(buf[2:4], "little") & 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
    elif chunk == b"VP8L":
        fh.seek(21)
        buf = fh.read(4)
        if len(buf) == 4:
            w = 1 + (((buf[1] & 0x3F) << 8) | buf[0])
            h = 1 + (((buf[3] & 0x0F) << 10) | (buf[2] << 2) | ((buf[1] & 0xC0) >> 6))
            return (w, h) if w > 0 and h > 0 else None
    elif chunk == b"VP8X":
        fh.seek(24)
        buf = fh.read(6)
        if len(buf) == 6:
            w = 1 + int.from_bytes(buf[0:3], "little")
            h = 1 + int.from_bytes(buf[3:6], "little")
            return (w, h) if w > 0 and h > 0 else None
    return None


def _read_jpeg_size(fh: BinaryIO) -> tuple[int, int] | None:
    fh.seek(2)
    while True:
        marker_bytes = fh.read(2)
        if len(marker_bytes) < 2 or marker_bytes[0] != 0xFF:
            return None
        marker = marker_bytes[1]
        if marker in _JPEG_SOF_MARKERS:
            fh.read(3)
            h = int.from_bytes(fh.read(2), "big")
            w = int.from_bytes(fh.read(2), "big")
            return (w, h) if w > 0 and h > 0 else None
        if marker in (0xD9, 0xDA):
            return None
        length_bytes = fh.read(2)
        if len(length_bytes) < 2:
            return None
        length = int.from_bytes(length_bytes, "big")
        if length < 2:
            return None
        fh.seek(length - 2, 1)


def _read_image_size(path: Path) -> tuple[int, int] | None:
    """Reads width and height from PNG, WebP, or JPEG image headers without external dependencies."""
    if not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
            if len(head) < 16:
                return None
            if head.startswith(b"\x89PNG\r\n\x1a\n"):
                return _read_png_size(head)
            if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
                return _read_webp_size(fh, head[12:16])
            if head.startswith(b"\xff\xd8"):
                return _read_jpeg_size(fh)
    except Exception as exc:
        logger.debug("Failed reading image dimensions from %s: %s", path, exc)
    return None


def _get_costume_sprite_size(root: Path, costume_id: str, available: dict[str, Any]) -> tuple[int, int] | None:
    from galgame2voice.services.portrait_manifest import find_portrait_file

    for sp in available.values():
        if isinstance(sp, dict):
            w, h = sp.get("width"), sp.get("height")
            if _is_finite_number(w) and _is_finite_number(h) and w > 0 and h > 0:
                return int(w), int(h)
    for sp in available.values():
        if isinstance(sp, dict) and "file" in sp:
            path = find_portrait_file(root, f"{costume_id}/{sp['file']}")
            size = _read_image_size(path) if path is not None else None
            if size is not None:
                return size
    return None


def _validate_face_rect(rect: Any, sprite_size: tuple[int, int] | None) -> dict[str, Any] | None:
    try:
        parsed = FaceRectSpec.model_validate(rect)
    except ValidationError:
        return None
    if sprite_size is not None:
        sw, sh = sprite_size
        if parsed.x + parsed.width > sw or parsed.y + parsed.height > sh:
            return None
    return parsed.model_dump()


def _validate_head_anchor(anchor: Any) -> dict[str, Any] | None:
    try:
        return HeadAnchorSpec.model_validate(anchor).model_dump()
    except ValidationError:
        return None


def _validate_crop(crop: Any) -> dict[str, Any] | None:
    try:
        return CropRectSpec.model_validate(crop).model_dump()
    except ValidationError:
        return None
