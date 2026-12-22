"""Adds or corrects one emotion's reference clip in an installed character package (the audition bench's edit form)."""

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
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileUpdate
from galgame2voice.database.session import get_db
from galgame2voice.services.builtin_characters import is_builtin_profile
from galgame2voice.services.character_archive_extract import _rmtree_force
from galgame2voice.services.character_manager import CharacterManager, get_character_manager
from galgame2voice.services.character_package_create import (
    _ALLOWED_AUDIO_EXTS,
    MAX_AUDIO_FILE_BYTES,
    _parse_emotions_field,
    _slugify_asset_name,
)
from galgame2voice.services.character_voice_catalog import get_character_voice_catalog
from galgame2voice.services.character_voice_helpers import _restore_manifest
from galgame2voice.services.multipart_upload import UploadedPart, parse_multipart_upload
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.voice_audition_check import find_package_folder_for_profile
from galgame2voice.text_encoding import decode_text
from galgame2voice.utils.async_tasks import await_protected
from galgame2voice.utils.audio_spec import REFERENCE_AUDIO_MAX_SECONDS, REFERENCE_AUDIO_MIN_SECONDS
from galgame2voice.utils.logger import sanitize_error_detail
from galgame2voice.utils.path_guard import to_project_relative_path

logger = logging.getLogger("galgame2voice.services.character_emotion_edit")

_MAX_REQUEST_BYTES = MAX_AUDIO_FILE_BYTES + 1024 * 1024
_MAX_PARTS = 4  # emotion, text, lang, audio


def _digest(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _check_clip(part: UploadedPart, label: str) -> str:
    """Refuses a clip the voice engine would refuse; returns its extension."""
    if part.size_bytes <= 0:
        raise HTTPException(422, f"{label}的参考音频是空文件，请重新选择")
    if part.size_bytes > MAX_AUDIO_FILE_BYTES:
        raise HTTPException(422, f"{label}的参考音频太大（超过 {MAX_AUDIO_FILE_BYTES // (1024 * 1024)} MiB 上限）")
    ext = Path(part.filename or "").suffix.lower() or ".wav"
    if ext not in _ALLOWED_AUDIO_EXTS:
        raise HTTPException(422, f"{label}的音频格式不支持（{ext}），请使用 wav / ogg / mp3 / flac 等常见格式")
    # The duration reader goes by the extension, which the uploaded part does not have.
    named = part.path.with_name(f"clip{ext}")
    os.replace(part.path, named)
    duration = TtsService.get_audio_duration(named)
    if duration is None:
        raise HTTPException(422, f"{label}的参考音频读不出来，请重新导出成 .wav 再试")
    if not REFERENCE_AUDIO_MIN_SECONDS <= duration <= REFERENCE_AUDIO_MAX_SECONDS:
        raise HTTPException(
            422,
            f"{label}的参考音频长 {duration:.1f} 秒，需要 "
            f"{REFERENCE_AUDIO_MIN_SECONDS:g}–{REFERENCE_AUDIO_MAX_SECONDS:g} 秒，请裁剪或重录",
        )
    return ext


def _apply_to_package(
    pkg: Any,
    folder: Path,
    row: dict[str, str],
    clip: Path | None,
) -> tuple[bytes, Path | None, Path | None]:
    """Writes the clip and the manifest; returns the old manifest, the new clip and the clip it replaced."""
    manifest_path = folder / "manifest.json"
    original = manifest_path.read_bytes()
    try:
        manifest = json.loads(decode_text(original))
    except ValueError as exc:
        raise HTTPException(422, "角色包的 manifest.json 不是有效的 JSON，请先修好再试") from exc
    emotions = manifest.get("emotions") if isinstance(manifest, dict) else None
    if not isinstance(emotions, dict):
        raise HTTPException(422, "角色包的 manifest.json 里没有情绪列表，请先修好再试")

    key = CharacterManager._match_emotion_key(emotions, row["name"]) or row["name"]
    label = f"情绪「{key}」"
    entry = dict(emotions[key]) if isinstance(emotions.get(key), dict) else {}

    clips: dict[str, Path] = {}
    for name, value in emotions.items():
        found = pkg.find_audio_path(str(value.get("audio") or ""))[0] if isinstance(value, dict) else None
        if found is not None and found.is_file():
            clips[name] = found.resolve()
    current = clips.pop(key, None)
    if clip is None and current is None:
        raise HTTPException(422, f"{label}还没有可用的参考音频，请选择一段 3–10 秒的音频")

    new_clip: Path | None = None
    if clip is not None:
        digest = _digest(clip)
        for name, path in clips.items():
            if _digest(path) == digest:
                raise HTTPException(422, f"这段音频已经用在情绪「{name}」上了，每种情绪要用不同的音频")
        refs = folder / "refs"
        if refs.exists() and not refs.resolve().is_relative_to(folder.resolve()):
            raise HTTPException(422, "角色包的 refs 文件夹指向了别处，无法写入音频")
        refs.mkdir(exist_ok=True)
        # A name of its own: audio already synthesized from the old clip is cached under the old path.
        slug = _slugify_asset_name(key, "emo", 0, set())
        new_clip = refs / f"{slug}_{digest[:8]}{clip.suffix}"
        if current is not None and new_clip.resolve() == current:
            new_clip = None  # the same clip again
        else:
            shutil.copyfile(clip, new_clip)
            entry["audio"] = f"refs/{new_clip.name}"
    entry["text"] = row["text"]
    entry["lang"] = row["lang"]
    emotions[key] = entry
    try:
        _restore_manifest(manifest_path, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except OSError:
        if new_clip is not None:
            new_clip.unlink(missing_ok=True)
        raise
    replaced = current if new_clip is not None and current is not None and current not in clips.values() else None
    return original, new_clip, replaced


async def save_character_emotion(character_id: int, request: Request) -> dict[str, Any]:
    """Handles PUT /api/characters/{character_id}/emotions."""
    async with get_db() as conn:
        prof = await crud.get_voice_profile(conn, character_id)
        profiles = await crud.list_voice_profiles(conn)
    if prof is None:
        raise HTTPException(404, "找不到这个角色，可能已被删除，请刷新页面")
    if is_builtin_profile(prof):
        raise HTTPException(422, "内置角色不能修改情绪音频")

    temp_root = get_settings().data_dir / "character_create"
    await asyncio.to_thread(temp_root.mkdir, parents=True, exist_ok=True)
    staging = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="emo-", dir=str(temp_root)))
    try:
        payload = await parse_multipart_upload(
            request, staging / "uploads", max_total_bytes=_MAX_REQUEST_BYTES, max_parts=_MAX_PARTS
        )
        row = _parse_emotions_field(json.dumps([{
            "name": payload.fields.get("emotion", ""),
            "text": payload.fields.get("text", ""),
            "lang": payload.fields.get("lang", ""),
        }]))[0]
        part = payload.files.get("audio")
        clip: Path | None = None
        if part is not None:
            ext = await asyncio.to_thread(_check_clip, part, f"情绪「{row['name']}」")
            clip = part.path.with_name(f"clip{ext}")

        rescan_lock = getattr(request.app.state, "character_rescan_lock", None)
        if rescan_lock is None:
            rescan_lock = request.app.state.character_rescan_lock = asyncio.Lock()
        catalog = get_character_voice_catalog()
        async with rescan_lock, catalog._get_loop_lock(catalog._persona_locks):
            # Once files change, a closed page must not leave the package half written.
            await await_protected(_write_and_sync(prof, profiles, row, clip, catalog))
    finally:
        await asyncio.to_thread(_rmtree_force, staging)
    return {"status": "ok", "character_id": character_id, "emotion": row["name"]}


async def _write_and_sync(prof: Any, profiles: list[Any], row: dict[str, str], clip: Path | None, catalog: Any) -> None:
    mgr = get_character_manager()
    pkg, folder = await asyncio.to_thread(find_package_folder_for_profile, prof, profiles, mgr)
    if pkg is None or folder is None:
        raise HTTPException(422, "这个音色不是角色包，没有情绪列表可以修改")
    try:
        original, new_clip, replaced = await asyncio.to_thread(_apply_to_package, pkg, folder, row, clip)
    except OSError as exc:
        logger.warning("Writing emotion of character %s failed: %s", prof.id, sanitize_error_detail(exc))
        raise HTTPException(500, "写入角色包失败，请检查角色包文件夹能不能写入、磁盘有没有空间") from exc
    try:
        await catalog.rescan_packages_unlocked()
        if replaced is not None and new_clip is not None:
            await _follow_replaced_clip(prof.id, replaced, new_clip, row)
    except Exception as exc:
        logger.warning("Emotion of character %s not saved, package restored: %s", prof.id, sanitize_error_detail(exc))
        await asyncio.to_thread(_restore_manifest, folder / "manifest.json", original)
        if new_clip is not None:
            new_clip.unlink(missing_ok=True)
        await catalog.rescan_packages_unlocked()
        raise HTTPException(500, "保存没有成功，角色包已恢复原样，请稍后再试") from exc
    if replaced is not None and replaced.is_relative_to(folder.resolve()):
        try:
            replaced.unlink()
        except OSError as exc:  # Windows keeps a file that is being read; it is only left over.
            logger.info("Replaced reference clip left in place: %s", sanitize_error_detail(exc))


async def _follow_replaced_clip(profile_id: int, replaced: Path, new_clip: Path, row: dict[str, str]) -> None:
    """The profile's own default reference moves along when it was the replaced clip."""
    root = get_settings().project_root
    async with get_db() as conn:
        prof = await crud.get_voice_profile(conn, profile_id)
        reference = (prof.ref_audio_path or "") if prof is not None else ""
        if not reference or (root / reference).resolve() != replaced:
            return
        await crud.update_voice_profile(conn, profile_id, VoiceProfileUpdate(
            ref_audio_path=to_project_relative_path(new_clip), prompt_text=row["text"], prompt_lang=row["lang"],
        ))
