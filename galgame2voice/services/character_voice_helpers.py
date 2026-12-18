"""
Path, audio validation, and manifest rollback helpers for CharacterVoiceCatalog.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from typing import Any

import aiosqlite
from fastapi import HTTPException, status

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import _run_uncancellable
from galgame2voice.services.character_identity import (
    identity_key,
    owned_package_for_profile,
)
from galgame2voice.text_encoding import decode_text
from galgame2voice.utils.audio_spec import (
    REFERENCE_AUDIO_MAX_SECONDS,
    REFERENCE_AUDIO_MIN_SECONDS,
    probe_audio_duration_seconds,
    resolve_reference_audio_path,
)
from galgame2voice.utils.logger import sanitize_error_detail

logger = logging.getLogger("galgame2voice.services.character_voice_catalog")

_PICKABLE_AUDIO_SUFFIXES = (".wav", ".ogg", ".mp3", ".flac")


def _package_folder(char_mgr: Any, profile: Any, profiles: list[Any]) -> Path | None:
    """The folder under characters/ that a rescan would rebuild this voice from, if any."""
    try:
        package = owned_package_for_profile(profile, profiles, char_mgr)
    except Exception as exc:  # An unreadable catalog must not block deleting the row.
        logger.warning("删除音色时读取角色包失败，只删除音色记录：%s", sanitize_error_detail(exc))
        return None
    if package is None or not getattr(package, "is_valid", True):
        return None
    folder = getattr(package, "folder_path", None)
    if folder is None:
        return None
    folder = Path(folder)
    if folder.parent != Path(char_mgr.characters_dir).resolve() or not folder.is_dir():
        return None
    return folder


def _voices_using_folder(folder: Path, profile: Any, profiles: list[Any]) -> list[str]:
    """Names of the other voices (custom voices made from this package's model or audio) using files in it."""
    profile_id = _field(profile, "id")
    names: list[str] = []
    for other in profiles:
        if _field(other, "id") == profile_id:
            continue
        for key in ("gpt_weights_path", "sovits_weights_path", "ref_audio_path"):
            used = _resolved_path(_field(other, key))
            if used is not None and used.is_relative_to(folder):
                names.append(str(_field(other, "name")))
                break
    return names


def _field(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def _resolved_path(value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value.strip())
    if not path.is_absolute():
        path = Path(get_settings().project_root) / path
    try:
        return path.resolve()
    except OSError:
        return None


def _move_folder(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    # shutil.move falls back to copytree + rmtree on any OSError, deleting unlocked files when a file is open on Windows.
    try:
        os.rename(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.move(str(source), str(target))


def _starts_like_audio(head: bytes) -> bool:
    """True when the first bytes are a WAV, Ogg, FLAC or MP3 header (the engine reads by content)."""
    if head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE":
        return True
    if head[:4] in (b"OggS", b"fLaC") or head[:3] == b"ID3":
        return True
    # MPEG audio frame sync; layer bits 00 (AAC ADTS) are not MP3.
    return len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] & 0x06) != 0


def _refuse_if_not_audio(found: Path) -> None:
    """A video or m4a renamed to .wav cannot be measured; say what it is instead of saving it."""
    suffix = found.suffix.lower()
    if suffix not in _PICKABLE_AUDIO_SUFFIXES:
        return
    try:
        with found.open("rb") as audio:
            head = audio.read(12)
    except OSError:
        return
    if _starts_like_audio(head) or probe_audio_duration_seconds(str(found)) is not None:
        return
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=(
            f"这个文件不是真正的 {suffix} 音频（可能是改了扩展名的视频或其他格式），"
            "请先转换成 wav/ogg/mp3/flac 再选择。"
        ),
    )


def _check_reference_audio_length(ref_audio_path: str | None) -> None:
    """GPT-SoVITS refuses reference audio outside 3~10 s on every line; say so when saving.

    A file that is missing or whose length cannot be read is left for the engine to judge,
    unless it is not audio at all (a video or m4a renamed to .wav).
    """
    if not ref_audio_path or not ref_audio_path.strip():
        return
    found = Path(resolve_reference_audio_path(ref_audio_path.strip()))
    if not found.is_file():
        return
    _refuse_if_not_audio(found)
    duration = probe_audio_duration_seconds(str(found))
    # An MP3 without a gapless header is measured with the encoder's start delay and end padding,
    # which some decoders trim: let a clip just over the limit through rather than refuse a good one.
    slack = 0.15 if found.suffix.lower() == ".mp3" else 0.0
    if duration is None or REFERENCE_AUDIO_MIN_SECONDS <= duration <= REFERENCE_AUDIO_MAX_SECONDS + slack:
        return
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=(
            f"参考音频长 {duration:.1f} 秒，GPT-SoVITS 只接受 "
            f"{REFERENCE_AUDIO_MIN_SECONDS:g}～{REFERENCE_AUDIO_MAX_SECONDS:g} 秒的参考音频，请换一段。"
        ),
    )


def _duplicate_name_error(name: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"已有名为「{name.strip()}」的音色，请换一个名称。",
    )


def _raise_if_duplicate_name(exc: sqlite3.IntegrityError, name: str | None) -> None:
    """Voice names are unique; say so instead of passing SQLite's English text on."""
    if name is not None and "voice_profiles.name" in str(exc):
        raise _duplicate_name_error(name) from exc


async def _raise_if_name_identity_taken(
    conn: aiosqlite.Connection,
    name: str | None,
    *,
    exclude_id: int | None = None,
) -> None:
    """Names are matched by identity_key everywhere else, so "alice" is "Alice"'s name too."""
    key = identity_key(name) if name is not None else ""
    if not key:
        return
    for existing in await crud.list_voice_profiles(conn):
        if existing.id != exclude_id and identity_key(existing.name) == key:
            raise _duplicate_name_error(existing.name)


def _restore_manifest(manifest_path: Path, original: bytes) -> None:
    """Atomically restores manifest.json back to original bytes."""
    tmp_path = manifest_path.with_name("manifest.json.tmp")
    try:
        tmp_path.write_bytes(original)
        os.replace(tmp_path, manifest_path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


async def _rollback_manifest_and_cache(
    manifest_path: Path,
    original: bytes,
    mgr: Any,
) -> bool:
    """Restores manifest.json after an aborted post-replace step and refreshes CharacterManager."""
    restored = True
    try:
        _restore_manifest(manifest_path, original)
    except OSError as restore_exc:
        restored = False
        logger.warning("回滚角色包 manifest.json 失败: %s", sanitize_error_detail(restore_exc))
    _, exc, _ = await _run_uncancellable(asyncio.to_thread(mgr.discover_characters))
    if exc is not None:
        logger.warning("回滚角色包后刷新内存缓存失败: %s", exc)
    return restored


def _stage_manifest_system_prompt(
    manifest_path: Path,
    original_manifest: bytes,
    text: str,
) -> Path:
    """Parses manifest.json and writes updated system_prompt to manifest.json.tmp only."""
    try:
        data = json.loads(decode_text(original_manifest))
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"无法解析角色 manifest.json: {safe_err}",
        ) from exc

    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="无法解析角色 manifest.json: 根节点必须为 JSON 对象",
        )

    data["system_prompt"] = text
    tmp_path = manifest_path.with_name("manifest.json.tmp")
    try:
        tmp_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"写入角色 manifest.json 失败: {safe_err}",
        ) from exc
    return tmp_path
