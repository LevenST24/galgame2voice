"""
Voice Profile Router for galgame2voice.
Provides REST endpoints for listing, creating, updating, deleting voice profiles
and switching active character models with auto-rollback.
"""

import asyncio
import logging
import os as os
from typing import Any
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from galgame2voice.config import get_settings as get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.database.models import (
    VoiceProfileCreate,
    VoiceProfileUpdate,
)
from galgame2voice.routers.common import validate_positive_profile_id
from galgame2voice.services.character_manager import (
    get_character_default_tts_speed,
    get_character_manager,
    get_character_work,
)
from galgame2voice.services.character_voice_catalog import (
    VoiceProfileBusyError,
    get_character_voice_catalog,
)
from galgame2voice.services.voice_manager import get_voice_manager
from galgame2voice.routers.line_audio import router as line_audio_router
from galgame2voice.routers.voice_discovery import (
    _NATIVE_FILE_PICKER_CONFIG as _NATIVE_FILE_PICKER_CONFIG,
    _NATIVE_PICKER_EXECUTOR as _NATIVE_PICKER_EXECUTOR,
    _SCAN_EXCLUDED_DIRS as _SCAN_EXCLUDED_DIRS,
    _SCAN_LIST_LIMIT as _SCAN_LIST_LIMIT,
    _SCAN_TTL_SECONDS as _SCAN_TTL_SECONDS,
    _SYNTH_AUDIO_FILENAME_PATTERN as _SYNTH_AUDIO_FILENAME_PATTERN,
    BrowseFileRequest as BrowseFileRequest,
    _discover_gpt_sovits_roots as _discover_gpt_sovits_roots,
    _is_path_or_subpath_of_any as _is_path_or_subpath_of_any,
    _scan_cache as _scan_cache,
    _scan_models_sync as _scan_models_sync,
    open_native_file_dialog as open_native_file_dialog,
    router as voice_discovery_router,
    scan_discovered_models as scan_discovered_models,
)
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail
from galgame2voice.utils.path_guard import (
    discover_gpt_sovits_roots as discover_gpt_sovits_roots,
    to_project_relative_path,
)

logger = logging.getLogger("galgame2voice.routers.voice")
router = APIRouter(prefix="/api/voice", tags=["Voice Profiles & TTS"])
router.include_router(line_audio_router)
router.include_router(voice_discovery_router)


# ============================================================================
# Request & Response DTOs
# ============================================================================

class VoiceProfileCreateRequest(BaseModel):
    """Payload for creating a new voice profile referencing GPT/SoVITS model weights."""
    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = Field(default="", max_length=1000)
    gpt_weights_path: str = Field(..., min_length=1, max_length=1000)
    sovits_weights_path: str = Field(..., min_length=1, max_length=1000)
    refer_audio_path: str | None = Field(default=None, max_length=1000)
    ref_audio_path: str | None = Field(default=None, max_length=1000)
    refer_text: str | None = Field(default=None, max_length=500)
    prompt_text: str | None = Field(default=None, max_length=500)
    refer_language: str | None = Field(default=None, max_length=32)
    prompt_lang: str | None = Field(default=None, max_length=32)
    text_lang: str | None = Field(default="ja", max_length=32)
    system_prompt: str | None = Field(default="", max_length=20000)
    is_default: bool = False


class VoiceSwitchRequest(BaseModel):
    """Payload for switching active voice profile by ID or name."""
    profile_id: int | None = Field(default=None, ge=1)
    profile_name: str | None = Field(default=None, max_length=100)
    id: int | None = Field(default=None, ge=1)
    name: str | None = Field(default=None, max_length=100)
    force: bool = False


# ============================================================================
# 1. Voice Profile CRUD Endpoints
# ============================================================================

@router.get(
    "/profiles",
    summary="List Voice Profiles",
    description="Returns all character voice profiles and active profile ID.",
)
async def list_voice_profiles() -> dict[str, Any]:
    async with get_db() as conn:
        profiles = await crud.list_voice_profiles(conn)
        active = await crud.get_active_voice_profile(conn)
        return {
            "profiles": [
                {
                    **p.model_dump(),
                    "work": get_character_work(p.name, profiles=profiles),
                    "default_tts_speed": get_character_default_tts_speed(p.name, profiles=profiles),
                }
                for p in profiles
            ],
            "active_profile_id": active.id if active else (profiles[0].id if profiles else None),
            "catalog_warning": get_character_manager().catalog_warning,
        }


@router.post(
    "/profiles",
    status_code=status.HTTP_201_CREATED,
    summary="Create Voice Profile",
    description="Creates a new character voice profile with GPT/SoVITS weights and reference audio.",
)
async def create_voice_profile(req: VoiceProfileCreateRequest) -> dict[str, Any]:
    ref_audio = to_project_relative_path(req.refer_audio_path or req.ref_audio_path or "")
    prompt_txt = req.refer_text or req.prompt_text or ""
    prompt_l = req.refer_language or req.prompt_lang or "ja"
    text_l = req.text_lang or "ja"

    profile_dto = VoiceProfileCreate(
        name=req.name.strip(),
        description=req.description or "",
        gpt_weights_path=to_project_relative_path(req.gpt_weights_path).strip(),
        sovits_weights_path=to_project_relative_path(req.sovits_weights_path).strip(),
        ref_audio_path=ref_audio.strip(),
        prompt_text=prompt_txt.strip(),
        prompt_lang=prompt_l.strip(),
        text_lang=text_l.strip(),
        system_prompt=req.system_prompt or "",
        is_default=req.is_default,
    )

    try:
        created = await get_character_voice_catalog().create_profile(
            profile_dto,
            validate_paths=True,
            db_factory=get_db,
        )
        return {
            "id": created.id,
            "name": created.name,
            "status": "created",
            "profile": created.model_dump(),
        }
    except HTTPException:
        raise
    except Exception as exc:
        if describe_database_write_error(exc):
            raise
        logger.error("Failed to create voice profile '%s': %s", req.name, exc)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=sanitize_error_detail(exc)) from exc


@router.get(
    "/profiles/{profile_id}",
    summary="Get Voice Profile by ID",
    description="Returns detailed parameters of a single voice profile.",
)
async def get_voice_profile(profile_id: int) -> dict[str, Any]:
    validate_positive_profile_id(profile_id)
    async with get_db() as conn:
        profile = await crud.get_voice_profile(conn, profile_id)
        if not profile:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Voice profile ID {profile_id} not found",
            )
        return {"profile": profile.model_dump()}


@router.put(
    "/profiles/{profile_id}",
    summary="Update Voice Profile",
    description="Updates existing voice profile weights and prompt parameters.",
)
async def update_voice_profile(profile_id: int, req: VoiceProfileUpdate) -> dict[str, Any]:
    validate_positive_profile_id(profile_id)
    try:
        updated = await get_character_voice_catalog().update_profile(
            profile_id,
            req,
            validate_paths=True,
            db_factory=get_db,
        )
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Voice profile ID {profile_id} not found",
            )
        return {"status": "updated", "profile": updated.model_dump()}
    except HTTPException:
        raise
    except Exception as exc:
        if describe_database_write_error(exc):
            raise
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=sanitize_error_detail(exc),
        ) from exc


@router.delete(
    "/profiles/{profile_id}",
    summary="Delete Voice Profile",
    description="Deletes a voice profile by ID.",
)
async def delete_voice_profile(profile_id: int, request: Request) -> dict[str, Any]:
    validate_positive_profile_id(profile_id)
    try:
        lock = getattr(request.app.state, "character_rescan_lock", None)
        if lock is None:
            lock = request.app.state.character_rescan_lock = asyncio.Lock()
        result = await get_character_voice_catalog().delete_profile(
            profile_id,
            lock=lock,
            voice_manager=get_voice_manager(),
            db_factory=get_db,
        )
        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Voice profile ID {profile_id} not found",
            )
        return {"status": "deleted", "profile_id": profile_id, "moved_to": result["moved_to"]}
    except VoiceProfileBusyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        if describe_database_write_error(exc):
            raise
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=sanitize_error_detail(exc),
        ) from exc


# ============================================================================
# 2. Atomic Voice Model Switching & Memory Protection
# ============================================================================


@router.post(
    "/switch",
    summary="Switch Active Voice Profile",
    description="Atomically switches GPT-SoVITS weights to selected profile with automatic rollback.",
)
async def switch_voice(req: VoiceSwitchRequest) -> dict[str, Any]:
    profile = await get_character_voice_catalog().switch_active_profile(
        profile_id=req.profile_id if req.profile_id is not None else req.id,
        profile_name=req.profile_name or req.name,
        force=req.force,
        entity_label="Voice profile",
        id_field_name="profile_id",
        missing_detail="Missing profile_id or profile_name in switch request",
        character_manager=get_character_manager(),
        voice_manager=get_voice_manager(),
        db_factory=get_db,
    )
    return {
        "status": "switched",
        "profile": profile.name,
        "profile_id": profile.id,
    }
