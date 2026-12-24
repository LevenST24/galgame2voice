"""New-character wizard package builder for POST /api/characters/create.

Assembles uploaded portrait images, per-emotion reference audio clips, and
character metadata into a valid v2 character package archive, delegates
installation and validation to ``import_character_archive_file``, and runs
the pre-export package check (#1679) on the registered character.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
from typing import Any

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from galgame2voice.config import get_settings
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.schemas.character_manifest import (
    CHARACTER_IDENTITY_MAX_LENGTH,
    CHARACTER_WORK_RE,
    SOVITS_LANGUAGES,
)
from galgame2voice.services.builtin_characters import BUILTIN_CHARACTERS
from galgame2voice.services.character_archive_extract import (
    _ILLEGAL_FOLDER_CHARS_RE,
    _WINDOWS_RESERVED_NAMES,
    _rmtree_force,
)
from galgame2voice.services.character_behavior import (
    format_behavior_validation_error,
    save_character_behavior,
)
from galgame2voice.services.character_identity import identity_key
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.character_package_check import check_character_package
from galgame2voice.services.character_package_import import (
    _resolve_folder_name,
    import_character_archive_file,
)
from galgame2voice.services.multipart_upload import (
    MultipartPayload,
    UploadedPart,
    parse_multipart_upload,
)
from galgame2voice.services.portrait_geometry import _read_image_size

MAX_CREATE_REQUEST_BYTES = 128 * 1024 * 1024  # 128 MiB
MAX_PORTRAIT_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_AUDIO_FILE_BYTES = 32 * 1024 * 1024  # 32 MiB
MAX_EMOTIONS = 50
# 10 text fields (name, character_id, work, description, system_prompt,
# default_emotion, emotions, text_only, lore, openings) + 1 default portrait + up to 2 files per emotion
# (reference audio + optional emotion portrait).
MAX_CREATE_MULTIPART_PARTS = 10 + 1 + 2 * MAX_EMOTIONS  # 111
MAX_SYSTEM_PROMPT_CHARS = 20_000
MAX_DESCRIPTION_CHARS = 2_000

_ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_ALLOWED_AUDIO_EXTS = frozenset({".wav", ".ogg", ".mp3", ".flac", ".m4a", ".aac"})
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _slugify_asset_name(raw: str, prefix: str, index: int, used: set[str]) -> str:
    cleaned = _SAFE_SLUG_RE.sub("_", raw.strip().lower()).strip("_-")[:40]
    if not cleaned:
        digest = hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:8]
        cleaned = f"{prefix}_{index}_{digest}"
    candidate = cleaned
    suffix = 2
    while candidate in used:
        candidate = f"{cleaned}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _sniff_image_ext(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    return None


def _validate_and_inspect_image(part: UploadedPart, label: str) -> tuple[str, int, int]:
    if part.size_bytes <= 0:
        raise HTTPException(422, f"{label}文件为空，请重新选择图片")
    if part.size_bytes > MAX_PORTRAIT_IMAGE_BYTES:
        limit_mb = MAX_PORTRAIT_IMAGE_BYTES // (1024 * 1024)
        raise HTTPException(422, f"{label}太大（超过 {limit_mb} MiB 上限），请压缩后重试")
    ext = Path(part.filename).suffix.lower() if part.filename else ""
    if ext and ext not in _ALLOWED_IMAGE_EXTS:
        raise HTTPException(422, f"{label}格式不支持（{ext}），仅支持 PNG / JPG / WebP")
    canonical_ext = _sniff_image_ext(part.path)
    if canonical_ext is None:
        raise HTTPException(422, f"{label}不是有效的 PNG / JPG / WebP 图片，请重新选择")
    size = _read_image_size(part.path)
    if size is None or size[0] <= 0 or size[1] <= 0:
        raise HTTPException(422, f"{label}无法读取图片尺寸，请确认图片未损坏")
    return canonical_ext, size[0], size[1]


def _validate_character_id(raw_id: str, name: str) -> tuple[str, str]:
    cleaned_id = raw_id.strip()
    if not cleaned_id:
        auto_id = _resolve_folder_name(name)
        return auto_id, auto_id
    if len(cleaned_id) > CHARACTER_IDENTITY_MAX_LENGTH:
        raise HTTPException(422, f"角色 ID 不能超过 {CHARACTER_IDENTITY_MAX_LENGTH} 个字符")
    if ".." in cleaned_id or "/" in cleaned_id or "\\" in cleaned_id:
        raise HTTPException(422, "角色 ID 不能包含路径分隔符或 ..")
    if _ILLEGAL_FOLDER_CHARS_RE.search(cleaned_id) or cleaned_id in {".", ".."}:
        raise HTTPException(422, "角色 ID 包含非法字符，请改用字母、数字、下划线或短横线")
    if cleaned_id.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise HTTPException(422, f"角色 ID「{cleaned_id}」是系统保留名称，请换一个")
    folder_name = _resolve_folder_name(cleaned_id)
    return cleaned_id, folder_name


def _check_builtin_conflict(char_id: str, name: str) -> JSONResponse | None:
    id_key = identity_key(char_id)
    name_key = identity_key(name)
    for spec in BUILTIN_CHARACTERS:
        reserved = {identity_key(v) for v in (spec.id, spec.name, *spec.aliases)}
        if id_key in reserved or name_key in reserved:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "code": "package_exists",
                    "names": [spec.name],
                    "detail": f"角色名或 ID 与内置角色「{spec.name}」冲突，请更换名称或 ID",
                },
            )
    return None


def _parse_emotions_field(raw_json: str, *, text_only: bool = False) -> list[dict[str, str]]:
    """The emotions of a character; one that only writes needs no reference text for them."""
    if not raw_json or not raw_json.strip():
        raise HTTPException(422, "请至少添加一个情绪及其参考音频")
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(422, f"情绪列表不是有效的 JSON（第 {exc.lineno} 行附近）") from exc
    if not isinstance(parsed, list) or not parsed:
        raise HTTPException(422, "请至少添加一个情绪及其参考音频")
    if len(parsed) > MAX_EMOTIONS:
        raise HTTPException(422, f"情绪数量不能超过 {MAX_EMOTIONS} 个")

    seen_keys: set[str] = set()
    rows: list[dict[str, str]] = []
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            raise HTTPException(422, f"第 {idx + 1} 个情绪配置格式不对")
        emo_name = str(item.get("name") or "").strip()
        if not emo_name:
            raise HTTPException(422, f"第 {idx + 1} 个情绪的名称不能为空")
        if len(emo_name) > 64:
            raise HTTPException(422, f"情绪「{emo_name[:20]}…」名称不能超过 64 个字符")
        if "/" in emo_name or "\\" in emo_name or ".." in emo_name:
            raise HTTPException(422, f"情绪「{emo_name}」名称不能包含路径分隔符")
        emo_key = emo_name.lower()
        if emo_key in seen_keys:
            raise HTTPException(422, f"情绪名称「{emo_name}」重复，请修改为不同名称")
        seen_keys.add(emo_key)

        ref_text = str(item.get("text") or "").strip()
        if not ref_text and not text_only:
            raise HTTPException(422, f"情绪「{emo_name}」的参考文本不能为空")
        if len(ref_text) > 500:
            raise HTTPException(422, f"情绪「{emo_name}」的参考文本不能超过 500 个字符")

        raw_lang = str(item.get("lang") or "ja").strip().lower() or "ja"
        if raw_lang not in SOVITS_LANGUAGES:
            raise HTTPException(422, f"情绪「{emo_name}」的语言「{raw_lang}」不受支持，请选择 ja、zh 或 en")

        desc = str(item.get("description") or "").strip()
        rows.append({"name": emo_name, "text": ref_text, "lang": raw_lang, "description": desc})
    return rows


def _find_emotion_audio(payload: MultipartPayload, index: int, emo_name: str) -> UploadedPart | None:
    return payload.files.get(f"emotion_audio_{index}") or payload.files.get(f"audio_{emo_name}")


def _parse_card_extras(fields: dict[str, str]) -> CharacterBehaviorConfig | None:
    """The world book and the openings of a character card, kept in the pack's behavior.json."""
    found: dict[str, Any] = {}
    for key, label in (("lore", "设定资料"), ("openings", "开场")):
        raw_json = fields.get(key, "")
        if not raw_json.strip():
            continue
        try:
            entries = getattr(CharacterBehaviorConfig(**{key: json.loads(raw_json)}), key)
        except json.JSONDecodeError as exc:
            raise HTTPException(422, f"{label}格式错误，应为 JSON 数组") from exc
        except ValidationError as exc:
            raise HTTPException(422, f"{label}无效：{format_behavior_validation_error(exc)}") from exc
        if entries:
            found[key] = entries
    return CharacterBehaviorConfig(**found) if found else None


def _find_emotion_portrait(payload: MultipartPayload, index: int, emo_name: str) -> UploadedPart | None:
    return payload.files.get(f"portrait_emotion_{index}") or payload.files.get(f"portrait_{emo_name}")


def _assemble_package(
    payload: MultipartPayload,
    pkg_dir: Path,
    tar_path: Path,
    *,
    char_id: str,
    folder_name: str,
    name: str,
    work: str,
    description: str,
    system_prompt: str,
    default_emotion: str,
    emotion_rows: list[dict[str, str]],
    text_only: bool = False,
    behavior: CharacterBehaviorConfig | None = None,
) -> None:
    refs_dir = pkg_dir / "refs"
    costume_dir = pkg_dir / "portrait" / "default"
    refs_dir.mkdir(parents=True, exist_ok=True)
    costume_dir.mkdir(parents=True, exist_ok=True)

    # 1. Validate and copy default portrait
    default_portrait = payload.files.get("portrait_default")
    if default_portrait is None:
        raise HTTPException(422, "请至少上传一张默认立绘（PNG / JPG / WebP）")
    def_ext, def_w, def_h = _validate_and_inspect_image(default_portrait, "默认立绘")
    def_filename = f"default{def_ext}"
    shutil.copyfile(default_portrait.path, costume_dir / def_filename)

    sprites: dict[str, dict[str, Any]] = {
        "default": {"file": def_filename, "width": def_w, "height": def_h},
    }
    faces: dict[str, dict[str, Any]] = {
        "default": {"label": "默认"},
    }
    expression_sets: dict[str, list[dict[str, Any]]] = {}

    # 2. Validate and copy emotion audios + optional emotion portraits
    used_audio_slugs: set[str] = set()
    used_face_slugs: set[str] = {"default"}
    emotions_manifest: dict[str, dict[str, Any]] = {}

    for idx, row in enumerate(emotion_rows):
        emo_name = row["name"]
        if not text_only:
            audio_part = _find_emotion_audio(payload, idx, emo_name)
            if audio_part is None or audio_part.size_bytes <= 0:
                raise HTTPException(422, f"情绪「{emo_name}」缺少参考音频文件")
            if audio_part.size_bytes > MAX_AUDIO_FILE_BYTES:
                limit_mb = MAX_AUDIO_FILE_BYTES // (1024 * 1024)
                raise HTTPException(422, f"情绪「{emo_name}」的参考音频太大（超过 {limit_mb} MiB 上限）")

            audio_ext = Path(audio_part.filename).suffix.lower() if audio_part.filename else ".wav"
            if audio_ext not in _ALLOWED_AUDIO_EXTS:
                raise HTTPException(
                    422,
                    f"情绪「{emo_name}」的音频格式不支持（{audio_ext}），请使用 wav / ogg / mp3 / flac 等常见格式",
                )
            audio_slug = _slugify_asset_name(emo_name, "emo", idx, used_audio_slugs)
            audio_rel = f"refs/{audio_slug}{audio_ext}"
            shutil.copyfile(audio_part.path, pkg_dir / audio_rel)

            emo_entry: dict[str, Any] = {
                "audio": audio_rel,
                "text": row["text"],
                "lang": row["lang"],
            }
            if row["description"]:
                emo_entry["description"] = row["description"]
            emotions_manifest[emo_name] = emo_entry

        emo_portrait = _find_emotion_portrait(payload, idx, emo_name)
        if emo_portrait is not None:
            p_ext, p_w, p_h = _validate_and_inspect_image(emo_portrait, f"情绪「{emo_name}」的立绘")
            face_id = _slugify_asset_name(emo_name, "face", idx, used_face_slugs)
            p_filename = f"{face_id}{p_ext}"
            shutil.copyfile(emo_portrait.path, costume_dir / p_filename)
            sprites[face_id] = {"file": p_filename, "width": p_w, "height": p_h}
            faces[face_id] = {"label": row["description"] or emo_name}
            expression_sets[emo_name] = [
                {"id": face_id, "strength": 2},
                {"id": "default", "strength": 1},
            ]
        else:
            expression_sets[emo_name] = [{"id": "default", "strength": 1}]

    if "gentle" not in expression_sets:
        expression_sets["gentle"] = [{"id": "default", "strength": 1}]

    # 3. Write portrait/expressions.json (v2 format from docs/development/PORTRAIT_EXPORT.md)
    expressions_payload = {
        "default_costume": "default",
        "costumes": {
            "default": {
                "name": "默认服装",
                "sprites": sprites,
            }
        },
        "faces": faces,
        "expression_sets": expression_sets,
    }
    (pkg_dir / "portrait" / "expressions.json").write_text(
        json.dumps(expressions_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 4. Write manifest.json (v2)
    manifest: dict[str, Any] = {
        "manifest_version": "2.0",
        "id": char_id,
        "name": name,
        "version": "1.0.0",
        "description": description,
        "system_prompt": system_prompt,
        "default_emotion": default_emotion,
        "emotions": emotions_manifest,
        "portrait": {
            "default_costume": "default",
            "default_face": "default",
        },
    }
    if text_only:
        manifest["text_only"] = True
    if work:
        manifest["work"] = work
    (pkg_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if behavior is not None:
        save_character_behavior(pkg_dir, behavior)

    # 5. Pack into a .tar archive with top-level <folder_name>/ directory for import reuse
    with tarfile.open(tar_path, "w") as tf:
        tf.add(pkg_dir, arcname=folder_name)


async def create_character_package(request: Request) -> dict[str, Any] | JSONResponse:
    """Handles POST /api/characters/create multipart submission."""
    temp_root = get_settings().data_dir / "character_create"
    await asyncio.to_thread(temp_root.mkdir, parents=True, exist_ok=True)
    staging_dir = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="mk-", dir=str(temp_root)))
    try:
        payload = await parse_multipart_upload(
            request,
            staging_dir / "uploads",
            max_total_bytes=MAX_CREATE_REQUEST_BYTES,
            max_parts=MAX_CREATE_MULTIPART_PARTS,
        )
        name = payload.fields.get("name", "").strip()
        if not name:
            raise HTTPException(422, "角色名不能为空")
        if len(name) > CHARACTER_IDENTITY_MAX_LENGTH:
            raise HTTPException(422, f"角色名不能超过 {CHARACTER_IDENTITY_MAX_LENGTH} 个字符")

        raw_id = payload.fields.get("character_id", "")
        char_id, folder_name = _validate_character_id(raw_id, name)

        work = payload.fields.get("work", "").strip()
        if work and not CHARACTER_WORK_RE.fullmatch(work):
            raise HTTPException(422, "作品 ID 只能包含英文字母、数字、下划线或短横线（1–64 个字符）")

        description = payload.fields.get("description", "").strip()
        if len(description) > MAX_DESCRIPTION_CHARS:
            raise HTTPException(422, f"简介不能超过 {MAX_DESCRIPTION_CHARS} 个字符")

        system_prompt = payload.fields.get("system_prompt", "").strip()
        if not system_prompt:
            raise HTTPException(422, "人设文字不能为空")
        if len(system_prompt) > MAX_SYSTEM_PROMPT_CHARS:
            raise HTTPException(422, f"人设文字不能超过 {MAX_SYSTEM_PROMPT_CHARS} 个字符")

        text_only = payload.fields.get("text_only", "") == "1"
        emotion_rows = _parse_emotions_field(payload.fields.get("emotions", ""), text_only=text_only)
        behavior = _parse_card_extras(payload.fields)
        emo_map = {row["name"]: row for row in emotion_rows}
        raw_default = payload.fields.get("default_emotion", "").strip()
        if not raw_default:
            raise HTTPException(422, "请选择一个默认情绪")
        matched_default = CharacterManager._match_emotion_key(emo_map, raw_default)
        if matched_default is None:
            raise HTTPException(422, f"默认情绪「{raw_default}」不在情绪列表中，请重新选择")

        builtin_clash = _check_builtin_conflict(char_id, name)
        if builtin_clash is not None:
            return builtin_clash

        pkg_dir = staging_dir / "pkg"
        tar_path = staging_dir / f"{folder_name}.tar"
        await asyncio.to_thread(
            _assemble_package,
            payload,
            pkg_dir,
            tar_path,
            char_id=char_id,
            folder_name=folder_name,
            name=name,
            work=work,
            description=description,
            system_prompt=system_prompt,
            default_emotion=matched_default,
            emotion_rows=emotion_rows,
            text_only=text_only,
            behavior=behavior,
        )

        import_result = await import_character_archive_file(
            request,
            tar_path,
            filename=f"{folder_name}.tar",
            overwrite=False,
            same_name="",
            own_work=True,
        )
        if isinstance(import_result, JSONResponse):
            return import_result

        imported = import_result.get("imported") or []
        if not imported:
            raise HTTPException(500, "角色包已创建，但未能读取新注册的角色信息")
        item = imported[0]
        profile_id = int(item["profile_id"])
        report = await check_character_package(profile_id, include_assets=True)
        return {
            "status": "ok",
            "character_id": profile_id,
            "package_id": item["character_id"],
            "name": item["name"],
            "folder": item["folder"],
            "check": report.to_dict(),
        }
    finally:
        await asyncio.to_thread(_rmtree_force, staging_dir)


__all__ = ["create_character_package"]
