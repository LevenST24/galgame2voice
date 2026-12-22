"""Replaces a whole-image portrait, or gives one emotion its own picture, in an installed character package."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from galgame2voice.config import get_settings
from galgame2voice.schemas.portrait_manifest import VALID_EMOTIONS
from galgame2voice.services.character_archive_extract import _rmtree_force
from galgame2voice.services.character_package import _match_path_ignoring_case
from galgame2voice.services.character_package_create import (
    MAX_PORTRAIT_IMAGE_BYTES,
    _slugify_asset_name,
    _validate_and_inspect_image,
)
from galgame2voice.services.multipart_upload import UploadedPart, parse_multipart_upload
from galgame2voice.services.portrait_layer_offsets import _is_link, validate_portrait_root
from galgame2voice.services.portrait_manifest import _read_object, clear_portrait_manifest_cache, find_portrait_file
from galgame2voice.utils.async_tasks import await_protected
from galgame2voice.utils.logger import sanitize_error_detail

logger = logging.getLogger("galgame2voice.services.portrait_image_edit")

_MAX_REQUEST_BYTES = MAX_PORTRAIT_IMAGE_BYTES + 1024 * 1024
_NEW_INDEX: dict[str, Any] = {
    "default_costume": "default",
    "costumes": {"default": {"name": "默认服装", "sprites": {}}},
    "faces": {},
    "expression_sets": {},
}


def _load_index(portrait_dir: Path) -> dict[str, Any]:
    """The editable expressions.json, or a new one when the character has no portrait yet."""
    if _match_path_ignoring_case(portrait_dir, "layers.json")[0] is not None:
        raise HTTPException(422, "这个角色用的是分层立绘，不能整张替换")
    path = portrait_dir / "expressions.json"
    if not path.exists():
        if (portrait_dir / "manifest.json").exists():
            raise HTTPException(422, "这个角色用的是旧格式立绘，暂时不能在网页里更换")
        return json.loads(json.dumps(_NEW_INDEX))
    index = _read_object(path)
    if index is None or not all(isinstance(index.get(key), dict) for key in ("costumes", "faces", "expression_sets")):
        raise HTTPException(422, "角色包的 portrait/expressions.json 内容不对，请先修好再试")
    if len(index["costumes"]) != 1:
        raise HTTPException(422, "这个角色有多套服装，暂时不能在网页里更换立绘")
    return index


def _top_face(pool: Any, sprites: dict[str, Any]) -> str | None:
    entries = [item for item in pool if isinstance(item, dict) and item.get("id") in sprites] if isinstance(pool, list) else []
    return max(entries, key=lambda item: item.get("strength") or 0)["id"] if entries else None


def _default_face(index: dict[str, Any], sprites: dict[str, Any]) -> str | None:
    """The face every emotion without its own picture shows."""
    if "default" in sprites:
        return "default"
    return _top_face(index["expression_sets"].get("gentle"), sprites) or next(iter(sprites), None)


def _face_for_emotion(index: dict[str, Any], sprites: dict[str, Any], emotion: str, default: str) -> str:
    """The emotion's own face, reused when nothing else shows it, else a new one put first in its list."""
    pools = index["expression_sets"]
    pool = pools.get(emotion)
    top = _top_face(pool, sprites)
    shared = {item.get("id") for name, items in pools.items() if name != emotion and isinstance(items, list)
              for item in items if isinstance(item, dict)}
    shared |= {face.get("blush") for face in index["faces"].values() if isinstance(face, dict)}
    if top is not None and top != default and top not in shared:
        return top
    face_id = _slugify_asset_name(emotion, "face", 0, set(sprites) | set(index["faces"]))
    rest = [item for item in pool if isinstance(item, dict)] if isinstance(pool, list) and pool else [{"id": default, "strength": 1}]
    strongest = max((item.get("strength") or 0) for item in rest)
    pools[emotion] = [{"id": face_id, "strength": strongest + 1}, *rest]
    return face_id


def _save_image(pack: Path, emotion: str, part: UploadedPart) -> None:
    ext, width, height = _validate_and_inspect_image(part, "立绘")
    portrait_dir = pack / "portrait"
    try:
        validate_portrait_root(portrait_dir, package_root=pack, require_exists=False)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    index = _load_index(portrait_dir)
    costume_id, costume = next(iter(index["costumes"].items()))
    costume_dir = portrait_dir / costume_id
    if not isinstance(costume, dict) or Path(costume_id).name != costume_id or _is_link(costume_dir):
        raise HTTPException(422, "角色包的 portrait/expressions.json 内容不对，请先修好再试")
    sprites = costume.get("sprites")
    if not isinstance(sprites, dict):
        sprites = costume["sprites"] = {}

    default = _default_face(index, sprites)
    if emotion:
        if default is None:
            raise HTTPException(422, "请先选好默认立绘，再给情绪配单独的立绘")
        face_id = _face_for_emotion(index, sprites, emotion, default)
    else:
        face_id = default or "default"
    previous = sprites.get(face_id)
    old_file = previous.get("file") if isinstance(previous, dict) else None

    digest = hashlib.md5(part.path.read_bytes()).hexdigest()[:8]
    name = f"{_slugify_asset_name(emotion or 'default', 'face', 0, set())}_{digest}{ext}"
    sprites[face_id] = {**(previous if isinstance(previous, dict) else {}), "file": name, "width": width, "height": height}
    index["faces"].setdefault(face_id, {"label": emotion or "默认"})
    if not index["expression_sets"].get("gentle"):
        index["expression_sets"]["gentle"] = [{"id": default or face_id, "strength": 1}]

    costume_dir.mkdir(parents=True, exist_ok=True)
    target = costume_dir / name
    existed = target.exists()
    temp = portrait_dir / "expressions.json.tmp"
    try:
        shutil.copyfile(part.path, target)
        temp.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, portrait_dir / "expressions.json")
    except OSError:
        temp.unlink(missing_ok=True)
        if not existed:
            target.unlink(missing_ok=True)
        raise
    finally:
        clear_portrait_manifest_cache()

    still_used = {item.get("file") for item in sprites.values() if isinstance(item, dict)}
    if isinstance(old_file, str) and old_file not in still_used:
        old = find_portrait_file(costume_dir, old_file) if Path(old_file).name == old_file else None
        try:
            if old is not None:
                old.unlink()
        except OSError as exc:  # only left over; Windows keeps a file that is being read
            logger.info("Replaced portrait left in place: %s", sanitize_error_detail(exc))


async def save_portrait_image(pack: Path, request: Request) -> str:
    """Handles the multipart form (emotion, image) for the package folder; returns the emotion, '' for the default."""
    temp_root = get_settings().data_dir / "character_create"
    await asyncio.to_thread(temp_root.mkdir, parents=True, exist_ok=True)
    staging = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="img-", dir=str(temp_root)))
    try:
        payload = await parse_multipart_upload(request, staging, max_total_bytes=_MAX_REQUEST_BYTES, max_parts=2)
        emotion = payload.fields.get("emotion", "").strip().lower()
        if emotion and emotion not in VALID_EMOTIONS:
            raise HTTPException(422, f"不认识的情绪「{emotion[:20]}」")
        part = payload.files.get("image")
        if part is None:
            raise HTTPException(422, "请选择一张立绘图片（PNG / JPG / WebP）")
        lock = getattr(request.app.state, "character_rescan_lock", None)
        if lock is None:
            lock = request.app.state.character_rescan_lock = asyncio.Lock()
        async with lock:
            try:
                await await_protected(asyncio.to_thread(_save_image, pack, emotion, part))
            except OSError as exc:
                logger.warning("Writing portrait failed: %s", sanitize_error_detail(exc))
                raise HTTPException(500, "写入角色包失败，请检查角色包文件夹能不能写入、磁盘有没有空间") from exc
    finally:
        await asyncio.to_thread(_rmtree_force, staging)
    return emotion
