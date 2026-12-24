"""
Character Management REST API Router for galgame2voice (/api/characters).
Provides unified character profile query, active character switching, and affection integration.
"""

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote
import aiosqlite
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, UserMemoryCreate
from galgame2voice.database.session import get_database_path, get_db
from galgame2voice.routers.common import validate_user_id
from galgame2voice.routers.persona_writer import router as persona_writer_router
from galgame2voice.routers.story_preview import router as story_preview_router
from galgame2voice.routers.voice_audition import router as voice_audition_router
from galgame2voice.security.media_urls import (
    get_media_signing_key,
    sign_media_url,
    verify_media_url_signature,
)
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.services.builtin_characters import (
    get_builtin_portrait,
    get_builtin_work,
    is_builtin_profile,
    is_text_only_profile,
    resolve_active_profile_id,
)
from galgame2voice.services.character_behavior import (
    BEHAVIOR_FILENAME,
    GENERIC_DEFAULT_BEHAVIOR,
    inspect_character_behavior,
    reset_character_behavior,
    resolve_character_behavior_with_source,
    save_character_behavior,
)
from galgame2voice.services.character_identity import identity_key, memory_owner_id
from galgame2voice.services.memory_layers import classify_memory_layer
from galgame2voice.services.memory_service import MAX_FACT_CHARS, TOLD_KEY_PREFIX
from galgame2voice.services.character_manager import get_character_manager, get_character_work
from galgame2voice.services.character_package_check import check_character_package
from galgame2voice.services.character_package_export import (
    EXPORT_READ_CHUNK_BYTES,
    CharacterExportCheckFailedError,
    CharacterExportNotFoundError,
    CharacterExportTooLargeError,
    CharacterExportUnsafePackError,
    build_content_disposition,
    export_character_package,
)
from galgame2voice.services.character_package_create import create_character_package
from galgame2voice.services.character_package_import import import_character_archive
from galgame2voice.services.character_voice_catalog import get_character_voice_catalog
from galgame2voice.services.chat_pipelines.context_builder import (
    _is_lookalike_voice,
    _resolve_context_voice_profile,
)
from galgame2voice.services.package_redeem import get_redeem_progress, redeem_download, redeem_list
from galgame2voice.schemas.character_manifest import clean_character_work
from galgame2voice.services.portrait_layer_offsets import (
    LAYER_OFFSETS_FILENAME,
    MAX_LAYER_OFFSETS_BYTES,
    _is_link,
    save_layer_offsets,
    validate_layer_offsets_payload,
    validate_portrait_root,
)
from galgame2voice.services.portrait_image_edit import save_portrait_image
from galgame2voice.services.portrait_manifest import (
    CANVAS_ID_RE,
    LAYER_FILE_NAME_RE,
    clear_portrait_manifest_cache,
    find_portrait_file,
    load_portrait_manifest,
    load_v3_layer_ids,
)
from galgame2voice.services.voice_manager import get_voice_manager
from galgame2voice.services.voice_resolver import (
    VoiceContextChangedError,
    VoiceContextUnavailableError,
    get_voice_resolver,
)
from galgame2voice.utils.logger import sanitize_error_detail

logger = logging.getLogger("galgame2voice.routers.characters")

router = APIRouter(prefix="/api/characters", tags=["characters"])
router.include_router(persona_writer_router)
router.include_router(story_preview_router)
router.include_router(voice_audition_router)
media_router = APIRouter(prefix="/api/media", tags=["media"])


async def _get_voice_profile_or_404(conn: aiosqlite.Connection, character_id: int) -> Any:
    """Fetches voice profile by ID or raises 404 HTTPException if not found."""
    prof = await crud.get_voice_profile(conn, character_id)
    if not prof:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Character with ID {character_id} not found",
        )
    return prof


async def _get_character_name_or_404(character_id: int) -> str:
    """Resolves character_id -> voice profile name via VoiceProfileResolver cache, raising 404 if missing."""
    if character_id < 1:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Character with ID {character_id} not found",
        )
    try:
        ctx = await get_voice_resolver().resolve_context(
            db_path=get_database_path(),
            profile_id=character_id,
        )
    except (VoiceContextChangedError, VoiceContextUnavailableError):
        async with get_db() as conn:
            prof = await _get_voice_profile_or_404(conn, character_id)
            return prof.name
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Character with ID {character_id} not found",
        )
    return ctx.name


def _rewrite_sprite_urls(data: dict[str, Any], character_id: int, root: Path) -> None:
    """把立绘清单里 sprites 和 v3 layers 的 file 路径改写为签名媒体 URL（密钥不可用时回退为旧版文件接口 URL）。"""
    sprites = data.get("sprites") or {}
    if not isinstance(sprites, dict):
        return
    signing_key = get_media_signing_key()
    if sprites:
        rewritten_sprites: dict[str, Any] = {}
        for costume_id, faces in sprites.items():
            if not isinstance(faces, dict):
                rewritten_sprites[costume_id] = faces
                continue
            rewritten_faces: dict[str, Any] = {}
            for face_key, sprite in faces.items():
                if isinstance(sprite, dict) and "file" in sprite:
                    sprite_copy = dict(sprite)
                    file_name = str(sprite_copy["file"]).rsplit("/", 1)[-1]
                    v = None
                    try:
                        info = (find_portrait_file(root, f"{costume_id}/{file_name}") or root / costume_id / file_name).stat()
                        v = f"{info.st_mtime_ns:x}-{info.st_size:x}"
                    except OSError:
                        pass

                    if signing_key is None:
                        url = (
                            f"/api/characters/{character_id}/portrait/file/"
                            f"{quote(costume_id, safe='')}/{quote(file_name, safe='')}"
                        )
                        if v:
                            url += f"?v={v}"
                        sprite_copy["file"] = url
                    else:
                        media_path = (
                            f"/api/media/portrait/{character_id}/"
                            f"{quote(costume_id, safe='')}/{quote(file_name, safe='')}"
                        )
                        sprite_copy["file"] = sign_media_url(media_path, v=v)
                    rewritten_faces[face_key] = sprite_copy
                else:
                    rewritten_faces[face_key] = sprite
            rewritten_sprites[costume_id] = rewritten_faces
        data["sprites"] = rewritten_sprites

    legacy = data.get("legacy")
    if isinstance(legacy, dict):
        legacy_copy = dict(legacy)
        _rewrite_sprite_urls(legacy_copy, character_id, root)
        data["legacy"] = legacy_copy

    layers = data.get("layers") or {}
    if isinstance(layers, dict) and layers:
        rewritten_layers: dict[str, Any] = {}
        for layer_key, layer in layers.items():
            if not isinstance(layer, dict) or "file" not in layer:
                rewritten_layers[layer_key] = layer
                continue
            layer_copy = dict(layer)
            raw_file = layer_copy["file"]
            canvas = layer_copy["canvas"]
            file_name = raw_file.rsplit("/", 1)[-1]
            v = None
            try:
                info = (find_portrait_file(root, raw_file) or root / raw_file).stat()
                v = f"{info.st_mtime_ns:x}-{info.st_size:x}"
            except OSError:
                pass
            if signing_key is None:
                url = (
                    f"/api/characters/{character_id}/portrait/layers/"
                    f"{quote(canvas, safe='')}/{quote(file_name, safe='')}"
                )
                if v:
                    url += f"?v={v}"
                layer_copy["file"] = url
            else:
                media_path = (
                    f"/api/media/portrait/{character_id}/layers/"
                    f"{quote(canvas, safe='')}/{quote(file_name, safe='')}"
                )
                layer_copy["file"] = sign_media_url(media_path, v=v)
            rewritten_layers[layer_key] = layer_copy
        data["layers"] = rewritten_layers


def _resolve_character_portrait(
    char_name: str, character_id: int | None = None, *, profiles: list[Any] | None = None
) -> dict[str, Any] | None:
    """Read numbered differentials and compatible legacy emotion portraits.

    With ``profiles``, a voice that only shares the package's alias or id while a profile carries the
    package's own name is a separate voice the player made, so it gets no art, as its persona and
    reference audio already stay its own.
    """
    if not char_name:
        return None
    mgr = get_character_manager()
    pkg = mgr.get_character(char_name)
    if pkg is None:
        return None
    own_key = identity_key(pkg.manifest.name)
    if (
        profiles is not None
        and identity_key(char_name) != own_key
        and any(identity_key(row.name) == own_key for row in profiles)
    ):
        return None

    portrait_dir = pkg.folder / "portrait"
    if _is_link(pkg.folder) or _is_link(portrait_dir) or portrait_dir.exists():
        try:
            if validate_portrait_root(portrait_dir, package_root=pkg.folder, require_exists=False) is None:
                return None
        except ValueError as exc:
            logger.warning("Ignoring unsafe portrait directory for %s: %s", char_name, exc)
            return None
    portrait = load_portrait_manifest(portrait_dir)
    if portrait is None:
        return None

    data: dict[str, Any] = {
        **portrait,
        "character_id": pkg.manifest.id,
        "character_name": pkg.manifest.name,
        "work": clean_character_work(getattr(pkg.manifest, "work", None)),
    }
    if character_id is not None:
        _rewrite_sprite_urls(data, character_id, pkg.folder / "portrait")
    return data


class CharacterSwitchRequest(BaseModel):
    character_id: int | None = Field(default=None, ge=1)
    character_name: str | None = Field(default=None, max_length=100)
    force: bool = False


def _resolve_character_list_metadata(
    profiles: list[Any],
) -> tuple[list[tuple[str | None, dict[str, Any] | None]], str | None]:
    """Resolves character works and portraits off the event loop in a single worker call."""
    resolved = [
        (
            (get_builtin_work(prof), get_builtin_portrait(prof))
            if is_builtin_profile(prof)
            else (
                get_character_work(prof.name, profiles=profiles),
                _resolve_character_portrait(prof.name, prof.id, profiles=profiles),
            )
        )
        for prof in profiles
    ]
    return resolved, get_character_manager().catalog_warning


@router.get(
    "",
    summary="List Characters",
    description="Returns all available character profiles with active flag and user affection state.",
)
async def list_characters(
    user_id: str = Query(default="default_user", min_length=1, max_length=128, description="User ID"),
) -> dict[str, Any]:
    clean_user = validate_user_id(user_id)

    try:
        async with get_db() as conn:
            profiles = await crud.list_voice_profiles(conn)
            active_profile = await crud.get_active_voice_profile(conn)
            active_id = resolve_active_profile_id(active_profile, profiles)

            profile_ids = [prof.id for prof in profiles]
            affections_by_id = await crud.get_user_affections_for_profiles(
                conn, user_id=clean_user, profile_ids=profile_ids
            )

        resolved_meta, catalog_warning = await asyncio.to_thread(_resolve_character_list_metadata, profiles)

        results = []
        for prof, (work, portrait) in zip(profiles, resolved_meta, strict=True):
            affection = affections_by_id.get(prof.id)
            results.append({
                "id": prof.id,
                "name": prof.name,
                "description": prof.description,
                "work": work,
                "package_id": prof.package_id,
                "is_builtin": is_builtin_profile(prof),
                "text_only": is_text_only_profile(prof),
                "is_active": (prof.id == active_id),
                "is_default": prof.is_default,
                "prompt_lang": prof.prompt_lang,
                "text_lang": prof.text_lang,
                "affection": affection.model_dump() if affection else None,
                "portrait": portrait,
            })

        return {
            "characters": results,
            "active_character_id": active_id,
            "total": len(results),
            "catalog_warning": catalog_warning,
        }
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list characters: {safe_err}",
        ) from exc


@router.post(
    "/rescan",
    summary="Rescan Character Packages",
    description="Re-discovers character packages in characters/ and synchronizes them with SQLite voice_profiles without restarting the server.",
)
async def rescan_character_packages(request: Request) -> dict[str, Any]:
    try:
        # Keep scan, DB synchronization and cache invalidation in request order.
        # Store the lock on the app so tests/apps with separate loops do not share it.
        lock = getattr(request.app.state, "character_rescan_lock", None)
        if lock is None:
            lock = request.app.state.character_rescan_lock = asyncio.Lock()
        return await get_character_voice_catalog().rescan_packages(
            lock=lock,
            character_manager=get_character_manager(),
            db_factory=get_db,
        )
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"扫描角色包失败: {safe_err}",
        ) from exc


@router.post(
    "/create",
    response_model=None,
    summary="Create Character Package via Wizard",
    description="Builds a valid v2 character package from uploaded portraits, per-emotion reference audio, and persona metadata, registers it, and runs pre-export checks.",
)
async def create_character_pack(request: Request) -> Any:
    try:
        return await create_character_package(request)
    except HTTPException:
        raise
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"新建角色包失败: {safe_err}",
        ) from exc


@router.post(
    "/import",
    response_model=None,
    summary="Import Character Package Archive",
    description="Streams a .zip or .tar character package archive, validates it, installs into characters/, and syncs voice_profiles.",
)
async def import_character_packages(
    request: Request,
    filename: str = Query(default="", max_length=512, description="Original archive or folder name"),
    overwrite: bool = Query(default=False, description="Backup and overwrite existing folder(s) with the same name"),
    same_name: Literal["", "replace", "keep_both"] = Query(
        default="", description="A voice the user made has the package's name: replace it, or rename it and keep both"
    ),
) -> Any:
    try:
        return await import_character_archive(
            request,
            filename=filename,
            overwrite=overwrite,
            same_name=same_name,
        )
    except HTTPException:
        raise
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导入角色包失败: {safe_err}",
        ) from exc


class RedeemCodeRequest(BaseModel):
    code: str = Field(default="", max_length=2048)
    package_id: str = Field(default="", max_length=128)
    overwrite: bool = False
    same_name: Literal["", "replace", "keep_both"] = ""


@router.post("/redeem/list")
async def list_redeem_packages(req: RedeemCodeRequest) -> dict[str, Any]:
    return await redeem_list(req.code)


@router.post("/redeem/download", response_model=None)
async def download_redeem_package(request: Request, req: RedeemCodeRequest) -> Any:
    return await redeem_download(
        request, code=req.code, package_id=req.package_id, overwrite=req.overwrite, same_name=req.same_name
    )


@router.get("/redeem/progress")
async def get_redeem_download_progress() -> dict[str, Any]:
    return get_redeem_progress()


async def _get_memory_session(conn: aiosqlite.Connection, session_id: str | None) -> tuple[Any | None, str]:
    """Returns the stored session and the user_id chat uses for its memories (same rule as build_chat_context)."""
    session = await crud.get_session(conn, session_id) if session_id else None
    return session, session.user_id if session and session.user_id else "default_user"


async def _resolve_memory_target(
    conn: aiosqlite.Connection,
    session_id: str | None,
    character_id: int | None,
) -> tuple[str, Any | None, int]:
    """Resolves (user_id, bound_profile_or_None, memory_owner_char_id) identically across memories & relationship APIs."""
    session, user_id = await _get_memory_session(conn, session_id)
    # Chat sends the browser's bound voice with every message and prefers it over the stored session
    # (chat_service resolves request -> tts_options -> session), so these endpoints follow the same order.
    hinted = await crud.get_voice_profile(conn, character_id) if character_id else None
    profile = await _resolve_context_voice_profile(conn, session, None, active_profile=hinted)
    resolved_char_id = memory_owner_id(profile.id if profile else None)
    return user_id, profile, resolved_char_id


def _format_memory_item(mem: Any) -> dict[str, Any]:
    """Serializes one UserMemoryResponse to the API memory item shape."""
    return {
        "id": mem.id,
        "category": mem.category,
        "fact_value": mem.fact_value,
        "layer": classify_memory_layer(mem.category, mem.fact_key),
        "fulfilled": bool(getattr(mem, "fulfilled_at", None)),
    }


def _count_promises(memories: list[Any]) -> dict[str, int]:
    """Counts active vs fulfilled promises from a character's memory list."""
    active = 0
    fulfilled = 0
    for mem in memories:
        if classify_memory_layer(mem.category, mem.fact_key) == "promise":
            if getattr(mem, "fulfilled_at", None):
                fulfilled += 1
            else:
                active += 1
    return {"active": active, "fulfilled": fulfilled}


def _build_affection_summary(affection: Any, behavior_config: Any) -> dict[str, Any]:
    """Computes clamped affection summary with level progress and custom/default stage name."""
    score = max(0, min(100, int(affection.affection_score)))
    level, _ = crud.calculate_affection_level(score)

    if level >= 5:
        next_level_score: int | None = None
        progress_percent = 100
    else:
        current_floor = (level - 1) * 20
        next_level_score = level * 20
        span = next_level_score - current_floor
        progress_percent = max(0, min(100, round((score - current_floor) * 100 / span)))

    return {
        "score": score,
        "level": level,
        "stage_name": _stage_name(score, behavior_config),
        "next_level_score": next_level_score,
        "progress_percent": progress_percent,
        "interaction_count": int(affection.interaction_count),
    }


def _stage_name(score: int, behavior_config: Any) -> str:
    custom_stage = behavior_config.resolve_stage(score) if behavior_config is not None else None
    return custom_stage.display_name if custom_stage is not None else crud.calculate_affection_level(score)[1]


class CharacterRelationshipRequest(BaseModel):
    level: int = Field(ge=1, le=5, strict=True)


class CharacterMemoryCreateRequest(BaseModel):
    category: Literal["fact", "relationship", "shared_event", "promise"]
    fact_value: str


class CharacterMemoryPatchRequest(BaseModel):
    fact_value: str | None = None
    fulfilled: bool | None = None

    @field_validator("fulfilled", mode="before")
    @classmethod
    def _strict_optional_bool(cls, value: Any) -> bool | None:
        if value is None:
            return None
        if not isinstance(value, bool):
            raise ValueError("fulfilled must be a boolean")
        return value


@router.get(
    "/memories",
    summary="List Character Memories",
    description="Lists the long-term memories of the character the given session chats with, newest first.",
)
async def list_character_memories_endpoint(
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
    character_id: int | None = Query(
        default=None, ge=1, description="Voice profile the browser session is bound to (chat sends it, so it wins)"
    ),
) -> dict[str, Any]:
    async with get_db() as conn:
        user_id, profile, resolved_char_id = await _resolve_memory_target(conn, session_id, character_id)
        memories = await crud.list_character_memories(conn, user_id, resolved_char_id)
        return {
            "character_id": resolved_char_id,
            "character_name": profile.name if profile else None,
            "memories": [_format_memory_item(mem) for mem in memories],
        }


@router.get(
    "/relationship",
    summary="Get Character Relationship Summary",
    description="Returns affection progress, unlocked milestones, and active/fulfilled promise counts for the current character.",
)
async def get_character_relationship_endpoint(
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
    character_id: int | None = Query(
        default=None, ge=1, description="Voice profile the browser session is bound to (chat sends it, so it wins)"
    ),
) -> dict[str, Any]:
    async with get_db() as conn:
        user_id, profile, resolved_char_id = await _resolve_memory_target(conn, session_id, character_id)
        memories = await crud.list_character_memories(conn, user_id, resolved_char_id)
        promises = _count_promises(memories)
        if profile is None:
            return {
                "character_id": None,
                "character_name": None,
                "has_behavior_pack": False,
                "affection": None,
                "milestones": [],
                "promises": promises,
            }

        affection = await crud.get_character_affection(conn, user_id=user_id, character_id=profile.id)
        if affection is None:
            affection = crud._build_default_affection_response(user_id=user_id, character_id=profile.id)

        is_lookalike = await _is_lookalike_voice(conn, profile.name, profile)

    if is_lookalike:
        behavior_config, has_behavior_pack = GENERIC_DEFAULT_BEHAVIOR, False
    else:
        behavior_config, has_behavior_pack = await asyncio.to_thread(
            resolve_character_behavior_with_source, profile.name
        )

    affection_summary = _build_affection_summary(affection, behavior_config)
    unlocked_set = set(affection.unlocked_dialogues or ())
    milestones = [
        {
            "level": ms.level,
            "title": ms.title or ms.id,
            "unlocked": (
                ms.id in unlocked_set
                or ms.is_reached(affection_summary["level"], affection_summary["score"])
            ),
            "description": ms.prompt_unlock or ms.chinese or "",
        }
        for ms in behavior_config.milestones
    ]

    return {
        "character_id": profile.id,
        "character_name": profile.name,
        "has_behavior_pack": has_behavior_pack,
        "affection": affection_summary,
        "levels": [_stage_name(floor, behavior_config) for floor in range(0, 100, 20)],
        "milestones": milestones,
        "promises": promises,
    }


@router.put(
    "/{character_id}/relationship",
    summary="Set Character Relationship Level",
    description="Moves the relationship to the start of the given level, for a character the player already knows well.",
)
async def put_character_relationship_endpoint(
    character_id: int,
    req: CharacterRelationshipRequest,
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
) -> dict[str, Any]:
    await _get_character_name_or_404(character_id)
    async with get_db() as conn:
        _, user_id = await _get_memory_session(conn, session_id)
        await crud.update_character_affection(
            conn, user_id, character_id, CharacterAffectionUpdate(affection_score=(req.level - 1) * 20)
        )
    return await get_character_relationship_endpoint(session_id=session_id, character_id=character_id)


def _clean_memory_value(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="记忆内容不能为空")
    if len(cleaned) > MAX_FACT_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"记忆内容不能超过 {MAX_FACT_CHARS} 个字符"
        )
    return cleaned


@router.post(
    "/{character_id}/memories",
    summary="Add Character Memory",
    description="Stores something the player wrote for the character to remember. The same words twice stay one memory.",
)
async def add_character_memory_endpoint(
    character_id: int,
    req: CharacterMemoryCreateRequest,
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
) -> dict[str, Any]:
    value = _clean_memory_value(req.fact_value)
    async with get_db() as conn:
        _, user_id = await _get_memory_session(conn, session_id)
        memory = await crud.upsert_memory(conn, UserMemoryCreate(
            user_id=user_id, character_id=character_id, category=req.category,
            fact_key=TOLD_KEY_PREFIX + hashlib.sha256(value.encode()).hexdigest()[:16], fact_value=value,
        ))
    return _format_memory_item(memory)


@router.patch(
    "/{character_id}/memories/{memory_id}",
    summary="Edit Character Memory or Toggle Promise Fulfillment",
    description="Updates a memory's text value (syncing nickname) and/or toggles fulfillment status for promise memories.",
)
async def patch_character_memory_endpoint(
    character_id: int,
    memory_id: int,
    req: CharacterMemoryPatchRequest,
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
) -> dict[str, Any]:
    if req.fact_value is None and req.fulfilled is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="请至少提供要修改的记忆内容或完成状态",
        )

    cleaned_value = _clean_memory_value(req.fact_value) if req.fact_value is not None else None

    async with get_db() as conn:
        _, user_id = await _get_memory_session(conn, session_id)
        try:
            updated = await crud.update_character_memory(
                conn,
                memory_id,
                user_id,
                character_id,
                fact_value=cleaned_value,
                fulfilled=req.fulfilled,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc

    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="这条记忆不存在或已被删除",
        )
    return _format_memory_item(updated)


@router.delete(
    "/{character_id}/memories/{memory_id}",
    summary="Delete Character Memory",
    description="Deletes one memory of the given character, clearing the matching custom_nickname.",
)
async def delete_character_memory_endpoint(
    character_id: int,
    memory_id: int,
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
) -> dict[str, Any]:
    async with get_db() as conn:
        _, user_id = await _get_memory_session(conn, session_id)
        if not await crud.delete_character_memory(conn, memory_id, user_id, character_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="这条记忆不存在或已被删除",
            )
    return {"status": "deleted"}


@router.get(
    "/{character_id}/portrait",
    summary="Get Character Standing CG Portrait Manifest",
    description="Returns available standing CG sprites, outfits, emotions and coordinates.",
)
async def get_character_portrait(character_id: int) -> dict[str, Any]:
    # Resolving the name through VoiceProfileResolver warms its cache for the layer and sprite fetches that follow.
    prof_name = await _get_character_name_or_404(character_id)
    async with get_db() as conn:
        profiles = await crud.list_voice_profiles(conn)
    prof = next((p for p in profiles if p.id == character_id), None)
    if prof is not None and is_builtin_profile(prof):
        builtin_portrait = get_builtin_portrait(prof)
        if not builtin_portrait:
            return {"enabled": False, "writable": False, "message": "No standing CG portrait available for this character"}
        return {"enabled": True, "writable": False, "is_builtin": True, **builtin_portrait}
    portrait = await asyncio.to_thread(_resolve_character_portrait, prof_name, character_id, profiles=profiles)
    if not portrait:
        # A package without art can be given some; a voice that is no package has nowhere to keep it.
        _prof, _is_lookalike, pack_folder = await _resolve_behavior_profile_and_folder(character_id)
        return {"enabled": False, "writable": pack_folder is not None, "message": "No standing CG portrait available for this character"}
    return {"enabled": True, "writable": True, **portrait}


@router.put(
    "/{character_id}/portrait/image",
    summary="Replace A Whole-Image Portrait",
    description="Multipart form: image, and an optional emotion that gets its own picture. Without one the default portrait is replaced.",
)
async def put_character_portrait_image(character_id: int, request: Request) -> dict[str, Any]:
    prof, _is_lookalike, pack_folder = await _resolve_behavior_profile_and_folder(character_id)
    if pack_folder is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="内置角色和自定义音色没有角色包，不能更换立绘",
        )
    emotion = await save_portrait_image(pack_folder, request)
    return {"status": "ok", "character_id": prof.id, "emotion": emotion}


@router.put(
    "/{character_id}/portrait/layer-offsets",
    summary="Save Layered Portrait Layer Offsets",
    description="Validates and atomically writes portrait/layer_offsets.json in the character's local package without modifying layers.json.",
)
async def put_character_portrait_layer_offsets(character_id: int, request: Request) -> dict[str, Any]:
    prof, _is_lookalike, pack_folder = await _resolve_behavior_profile_and_folder(character_id)
    if is_builtin_profile(prof):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="内置角色不支持保存立绘图层偏移",
        )
    if pack_folder is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该音色未关联本地角色包，无法保存立绘图层偏移",
        )

    portrait_dir = pack_folder / "portrait"
    try:
        valid_layer_ids = await asyncio.to_thread(
            load_v3_layer_ids,
            portrait_dir,
            package_root=pack_folder,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    if valid_layer_ids is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="该角色没有分层立绘，不支持图层偏移调整",
        )

    raw_body = await request.body()
    if len(raw_body) > MAX_LAYER_OFFSETS_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="图层偏移配置文件超过 512 KiB 上限",
        )
    try:
        raw_payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="请求体不是有效的 JSON",
        ) from None

    try:
        normalized_offsets = validate_layer_offsets_payload(raw_payload, valid_layer_ids)
        _saved_path, saved_offsets = await asyncio.to_thread(
            save_layer_offsets,
            portrait_dir,
            normalized_offsets,
            package_root=pack_folder,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except OSError as exc:
        logger.warning(
            "Failed to save portrait/layer_offsets.json for character %s (%s): %s",
            prof.id,
            prof.name,
            sanitize_error_detail(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="保存立绘图层偏移失败，请检查角色包目录写入权限",
        ) from exc

    clear_portrait_manifest_cache()
    return {
        "character_id": prof.id,
        "character_name": prof.name,
        "path": f"portrait/{LAYER_OFFSETS_FILENAME}",
        "writable": True,
        "layer_offsets": saved_offsets,
    }


_PORTRAIT_IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


@router.get(
    "/{character_id}/portrait/file/{costume}/{file_name}",
    summary="Get Character Portrait Sprite Image",
    description="Serves a standing CG portrait sprite image from the character's self-contained package.",
)
async def get_character_portrait_file(character_id: int, costume: str, file_name: str) -> FileResponse:
    # 安全：拒绝路径遍历
    if (
        not costume
        or not file_name
        or ".." in costume
        or ".." in file_name
        or any(ch in costume or ch in file_name for ch in ("/", "\\", ":", "\0"))
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite path")

    media_type = _PORTRAIT_IMAGE_MEDIA_TYPES.get(Path(file_name).suffix.lower())
    if media_type is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sprite image not found")

    prof_name = await _get_character_name_or_404(character_id)

    mgr = get_character_manager()
    pkg = mgr.get_character(prof_name)
    if pkg is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Character package not found")

    portraits_root = (pkg.folder / "portrait").resolve()
    found = find_portrait_file(portraits_root, f"{costume}/{file_name}")
    file_path = (found or portraits_root / costume / file_name).resolve()
    if not file_path.is_relative_to(portraits_root) or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sprite image not found")

    return FileResponse(
        str(file_path),
        media_type=media_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@media_router.get(
    "/portrait/{character_id}/{costume}/{file_name}",
    summary="Get Signed Character Portrait Sprite Image",
    description="Serves an HMAC-SHA256 signed, expiring standing CG portrait sprite image without requiring a console token header.",
)
async def get_media_portrait(
    request: Request,
    character_id: int,
    costume: str,
    file_name: str,
    v: str = Query(default=""),
    exp: str | None = Query(default=None),
    sig: str | None = Query(default=None),
) -> FileResponse:
    # 1. Reject path traversal
    raw_path = request.scope.get("raw_path", b"").decode("latin-1", errors="ignore")
    raw_lower = raw_path.lower()
    if "%2e%2e" in raw_lower or "%2f" in raw_lower or "%5c" in raw_lower:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite path")

    if (
        not costume
        or not file_name
        or ".." in costume
        or ".." in file_name
        or "/" in costume
        or "/" in file_name
        or "\\" in costume
        or "\\" in file_name
        or ":" in costume
        or ":" in file_name
        or "\0" in costume
        or "\0" in file_name
        or costume in (".", "..")
        or file_name in (".", "..")
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite path")

    unquoted_costume = unquote(costume)
    unquoted_file = unquote(file_name)
    if (
        ".." in unquoted_costume
        or ".." in unquoted_file
        or "/" in unquoted_costume
        or "/" in unquoted_file
        or "\\" in unquoted_costume
        or "\\" in unquoted_file
        or ":" in unquoted_costume
        or ":" in unquoted_file
        or "\0" in unquoted_costume
        or "\0" in unquoted_file
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite path")

    if Path(unquoted_costume).is_absolute() or Path(unquoted_file).is_absolute():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite path")

    # 2. Verify signature and expiry (missing, invalid, or expired -> 403 Forbidden)
    if not sig or exp is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    try:
        exp_int = int(exp)
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden") from None

    decoded_path = f"/api/media/portrait/{character_id}/{costume}/{file_name}"
    if not verify_media_url_signature(decoded_path, exp_int, v, sig):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    # 3. Locate character and file
    if character_id < 1:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Character not found")

    prof_name = await _get_character_name_or_404(character_id)

    mgr = get_character_manager()
    pkg = mgr.get_character(prof_name)
    if pkg is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Character package not found")

    portraits_root = (pkg.folder / "portrait").resolve()
    found = find_portrait_file(portraits_root, f"{costume}/{file_name}")
    file_path = (found or portraits_root / costume / file_name).resolve()
    if not file_path.is_relative_to(portraits_root) or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sprite image not found")

    if file_path.suffix.lower() not in {".png", ".webp", ".jpg", ".jpeg"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite file type")

    # 4. Cache-Control header: private, max-age capped at one day (86400s)
    now = time.time()
    seconds_until_exp = max(0, int(exp_int - now))
    max_age = min(seconds_until_exp, 86400)
    return FileResponse(str(file_path), headers={"Cache-Control": f"private, max-age={max_age}"})


def _validate_layer_segments(request: Request, canvas: str, file_name: str) -> tuple[str, str]:
    """Reject encoded separators and traversal before interpreting either segment."""
    raw_path = request.scope.get("raw_path", b"").decode("latin-1", errors="ignore").lower()
    if any(encoded in raw_path for encoded in ("%2e%2e", "%2f", "%5c")):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite path")

    for segments in ((canvas, file_name), (unquote(canvas), unquote(file_name))):
        for segment in segments:
            if (not segment or ".." in segment
                    or any(char in segment for char in ("/", "\\", ":", "\0"))
                    or segment in (".", "..") or Path(segment).is_absolute()):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sprite path")
        if not CANVAS_ID_RE.fullmatch(segments[0]) or not LAYER_FILE_NAME_RE.fullmatch(segments[1]):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid layer path")
    return unquote(canvas), unquote(file_name)


async def _resolve_layer_file(character_id: int, canvas: str, file_name: str) -> Path:
    if character_id < 1:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Character not found")
    prof_name = await _get_character_name_or_404(character_id)
    pkg = get_character_manager().get_character(prof_name)
    if pkg is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Character package not found")

    # Keep the expected canvas directory literal so symlinks cannot switch canvases.
    portraits_root = (pkg.folder / "portrait").resolve()
    found = find_portrait_file(portraits_root, f"layers/{canvas}/{file_name}")
    canvas_root = found.parent if found is not None else portraits_root / "layers" / canvas
    file_path = (canvas_root / (found.name if found is not None else file_name)).resolve()
    if not file_path.is_relative_to(canvas_root) or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sprite image not found")
    return file_path


@router.get("/{character_id}/portrait/layers/{canvas}/{file_name}")
async def get_character_portrait_layer(
    request: Request, character_id: int, canvas: str, file_name: str,
) -> FileResponse:
    canvas, file_name = _validate_layer_segments(request, canvas, file_name)
    return FileResponse(str(await _resolve_layer_file(character_id, canvas, file_name)))


@media_router.get("/portrait/{character_id}/layers/{canvas}/{file_name}")
async def get_media_portrait_layer(
    request: Request,
    character_id: int,
    canvas: str,
    file_name: str,
    v: str = Query(default=""),
    exp: str | None = Query(default=None),
    sig: str | None = Query(default=None),
) -> FileResponse:
    canvas, file_name = _validate_layer_segments(request, canvas, file_name)
    if not sig or exp is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    try:
        exp_int = int(exp)
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden") from None

    decoded_path = f"/api/media/portrait/{character_id}/layers/{canvas}/{file_name}"
    if not verify_media_url_signature(decoded_path, exp_int, v, sig):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    file_path = await _resolve_layer_file(character_id, canvas, file_name)
    seconds_until_exp = max(0, int(exp_int - time.time()))
    max_age = min(seconds_until_exp, 86400)
    return FileResponse(str(file_path), headers={"Cache-Control": f"private, max-age={max_age}"})


class SystemPromptUpdate(BaseModel):
    system_prompt: str = Field(
        ..., min_length=1, max_length=20000,
        description="角色人设提示词（写回角色包，全局生效）",
    )


@router.put(
    "/{character_id}/system-prompt",
    summary="Update Character System Prompt",
    description="Saves the persona prompt on this voice profile. When the profile belongs "
                "to a character package, also writes that package's manifest.json.",
)
async def update_character_system_prompt(character_id: int, req: SystemPromptUpdate) -> dict[str, Any]:
    return await get_character_voice_catalog().update_persona(
        character_id,
        req.system_prompt,
        update_profile_fn=crud.update_voice_profile,
        character_manager=get_character_manager(),
        db_factory=get_db,
    )


def _resolve_behavior_pack_folder(character_name: str) -> Path | None:
    """Returns the valid local character package folder for ``character_name``, or None."""
    pkg = get_character_manager().get_character(character_name)
    if pkg is None or not getattr(pkg, "is_valid", True):
        return None
    folder = getattr(pkg, "folder", None)
    if folder is None:
        return None
    pack_folder = Path(folder)
    return pack_folder if pack_folder.is_dir() else None


async def _resolve_behavior_profile_and_folder(character_id: int) -> tuple[Any, bool, Path | None]:
    """Resolves ``(voice_profile, is_lookalike, pack_folder_or_None)`` for behavior endpoints."""
    if character_id < 1:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Character with ID {character_id} not found",
        )
    async with get_db() as conn:
        prof = await _get_voice_profile_or_404(conn, character_id)
        if is_builtin_profile(prof):
            return prof, True, None
        is_lookalike = await _is_lookalike_voice(conn, prof.name, prof)
    if is_lookalike:
        return prof, True, None
    pack_folder = await asyncio.to_thread(_resolve_behavior_pack_folder, prof.name)
    return prof, False, pack_folder


@router.get(
    "/{character_id}/behavior",
    summary="Get Character Behavior Configuration",
    description="Returns the effective CharacterBehaviorConfig, its source, writability, and any on-disk validation warning.",
)
async def get_character_behavior(character_id: int) -> dict[str, Any]:
    prof, is_lookalike, pack_folder = await _resolve_behavior_profile_and_folder(character_id)
    has_pack_folder = pack_folder is not None
    if is_lookalike:
        config, source, validation_warning = GENERIC_DEFAULT_BEHAVIOR, "default", None
    else:
        config, source, validation_warning = await asyncio.to_thread(
            inspect_character_behavior,
            prof.name,
            pack_dir=pack_folder,
        )
    return {
        "character_id": prof.id,
        "character_name": prof.name,
        "is_builtin": is_builtin_profile(prof),
        "source": source,
        "has_pack_folder": has_pack_folder,
        "writable": has_pack_folder,
        "validation_warning": validation_warning,
        "config": config.model_dump(mode="json"),
    }


@router.put(
    "/{character_id}/behavior",
    summary="Save Character Behavior Configuration",
    description="Atomically writes a validated behavior.json to the character's local package folder and invalidates cache.",
)
async def put_character_behavior(character_id: int, req: CharacterBehaviorConfig) -> dict[str, Any]:
    prof, _is_lookalike, pack_folder = await _resolve_behavior_profile_and_folder(character_id)
    if pack_folder is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="内置角色不支持修改行为配置" if is_builtin_profile(prof) else "该音色未关联本地角色包，无法保存行为配置",
        )
    try:
        await asyncio.to_thread(save_character_behavior, pack_folder, req)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except OSError as exc:
        logger.warning(
            "Failed to save behavior.json for character %s (%s): %s",
            prof.id,
            prof.name,
            sanitize_error_detail(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="保存行为配置失败，请检查角色包目录写入权限",
        ) from exc
    return {
        "character_id": prof.id,
        "character_name": prof.name,
        "source": "pack",
        "has_pack_folder": True,
        "writable": True,
        "validation_warning": None,
        "path": BEHAVIOR_FILENAME,
        "config": req.model_dump(mode="json"),
    }


@router.delete(
    "/{character_id}/behavior",
    summary="Reset Character Behavior Configuration",
    description="Removes behavior.json from the character's local package folder, clears cache, and returns the fallback config.",
)
async def delete_character_behavior(character_id: int) -> dict[str, Any]:
    prof, _is_lookalike, pack_folder = await _resolve_behavior_profile_and_folder(character_id)
    if pack_folder is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="内置角色不支持重置行为配置" if is_builtin_profile(prof) else "该音色未关联本地角色包，无法重置行为配置",
        )
    try:
        removed = await asyncio.to_thread(reset_character_behavior, pack_folder)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except OSError as exc:
        logger.warning(
            "Failed to reset behavior.json for character %s (%s): %s",
            prof.id,
            prof.name,
            sanitize_error_detail(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="重置行为配置失败，请检查角色包目录写入权限",
        ) from exc
    config, source, validation_warning = await asyncio.to_thread(
        inspect_character_behavior,
        prof.name,
        pack_dir=pack_folder,
    )
    return {
        "character_id": prof.id,
        "character_name": prof.name,
        "removed": removed,
        "source": source,
        "has_pack_folder": True,
        "writable": True,
        "validation_warning": validation_warning,
        "config": config.model_dump(mode="json"),
    }


def _stream_and_close_archive(fileobj: Any) -> Any:
    """Streams chunks from an open temporary archive handle and always closes it."""
    try:
        while True:
            chunk = fileobj.read(EXPORT_READ_CHUNK_BYTES)
            if not chunk:
                break
            yield chunk
    finally:
        fileobj.close()


@router.get(
    "/{character_id}/check",
    summary="Check Character Package Before Export",
    description="Validates a character package for blocking errors and non-blocking warnings before exporting.",
)
async def check_character_pack(
    character_id: int,
    include_assets: bool = Query(
        default=True,
        description="Whether to check asset files (weights, reference audio, portraits). Set false for metadata-only checks.",
    ),
    include_weights: bool = Query(
        default=True,
        description="Whether to validate GPT/SoVITS voice weight fields and files. Set false for light-pack checks.",
    ),
) -> dict[str, Any]:
    try:
        report = await check_character_package(
            character_id,
            include_assets=include_assets,
            include_weights=include_weights,
        )
    except CharacterExportNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"检查角色包失败: {safe_err}",
        ) from exc
    return report.to_dict()


@router.get(
    "/{character_id}/export",
    response_class=StreamingResponse,
    summary="Export Character Package Archive",
    description="Exports a character's portable, re-importable .zip package archive with manifest.json, optional behavior.json, and optional assets.",
)
async def export_character_pack(
    character_id: int,
    include_assets: bool = Query(
        default=True,
        description="Include character assets (portraits, voice refs, weights). Set false for metadata-only export.",
    ),
    include_weights: bool = Query(
        default=True,
        description="Include GPT/SoVITS voice weights (.ckpt/.pth). Set false to export a light character pack.",
    ),
) -> StreamingResponse:
    try:
        export_kwargs: dict[str, Any] = {"include_assets": include_assets}
        if not include_weights:
            export_kwargs["include_weights"] = False
        exported = await export_character_package(character_id, **export_kwargs)
    except CharacterExportNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CharacterExportUnsafePackError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except CharacterExportTooLargeError as exc:
        raise HTTPException(
            status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
            detail=str(exc),
        ) from exc
    except CharacterExportCheckFailedError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": exc.report.summary,
                "errors": exc.report.errors,
                "warnings": exc.report.warnings,
                "issues": [item.to_dict() for item in exc.report.issues],
            },
        ) from exc
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导出角色包失败: {safe_err}",
        ) from exc

    headers = {
        "Content-Disposition": build_content_disposition(
            exported.download_filename,
            exported.ascii_filename,
        ),
        "Content-Length": str(exported.size_bytes),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(
        _stream_and_close_archive(exported.fileobj),
        media_type="application/zip",
        headers=headers,
    )


@router.post(
    "/switch",
    summary="Switch Active Character",
    description="Atomically switches the active character voice profile with memory safety and auto-rollback.",
)
async def switch_character(req: CharacterSwitchRequest) -> dict[str, Any]:
    profile = await get_character_voice_catalog().switch_active_profile(
        profile_id=req.character_id,
        profile_name=req.character_name,
        force=req.force,
        entity_label="Character",
        id_field_name="character_id",
        missing_detail="Missing character_id or character_name in switch request",
        character_manager=get_character_manager(),
        voice_manager=get_voice_manager(),
        db_factory=get_db,
    )
    return {
        "status": "switched",
        "character": profile.name,
        "character_id": profile.id,
    }
