"""
Voice Profile Router for galgame2voice.
Provides REST endpoints for listing, creating, updating, deleting voice profiles
and switching active character models with auto-rollback.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import logging
import os
from pathlib import Path
import time
from typing import Any
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.database.models import (
    VoiceProfileCreate,
    VoiceProfileUpdate,
)
from galgame2voice.routers.common import validate_positive_profile_id
from galgame2voice.services.audio_artifacts import GENERATED_AUDIO_NAME
from galgame2voice.services.builtin_characters import (
    get_builtin_work,
    is_builtin_profile,
    is_text_only_profile,
    resolve_active_profile_id,
)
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
from galgame2voice.routers.voice_readings import router as voice_readings_router
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail
from galgame2voice.utils.path_guard import (
    discover_gpt_sovits_roots,
    to_project_relative_path,
)

logger = logging.getLogger("galgame2voice.routers.voice")
router = APIRouter(prefix="/api/voice", tags=["Voice Profiles & TTS"])
router.include_router(line_audio_router)
router.include_router(voice_readings_router)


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
                    "work": get_builtin_work(p) if is_builtin_profile(p) else get_character_work(p.name, profiles=profiles),
                    "default_tts_speed": None if is_builtin_profile(p) else get_character_default_tts_speed(p.name, profiles=profiles),
                    "is_builtin": is_builtin_profile(p),
                    "text_only": is_text_only_profile(p),
                }
                for p in profiles
            ],
            "active_profile_id": resolve_active_profile_id(active, profiles),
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


# Tk interpreters and their finalizers must stay on one owning thread.
_NATIVE_PICKER_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="native-picker")


class BrowseFileRequest(BaseModel):
    """Payload specifying file picker filter criteria and initial directory."""
    file_type: str = Field(default="all", description="'gpt', 'sovits', 'audio', or 'all'")
    initial_dir: str | None = None


_NATIVE_FILE_PICKER_CONFIG: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "gpt": ("选择 GPT 权重文件 (.ckpt)", [("GPT 权重 (*.ckpt)", "*.ckpt"), ("所有文件 (*.*)", "*.*")]),
    "sovits": ("选择 SoVITS 权重文件 (.pth)", [("SoVITS 权重 (*.pth)", "*.pth"), ("所有文件 (*.*)", "*.*")]),
    "audio": (
        "选择参考音频文件 (.wav, .ogg, .mp3, .flac)",
        [("音频文件 (*.wav;*.ogg;*.mp3;*.flac)", "*.wav;*.ogg;*.mp3;*.flac"), ("所有文件 (*.*)", "*.*")],
    ),
}


@router.post(
    "/browse-file",
    summary="Open Native Windows File Browser",
    description="Opens native OS file dialog to let the user select a file (.ckpt, .pth, audio).",
)
async def open_native_file_dialog(
    req: BrowseFileRequest, request: Request = None  # type: ignore[assignment]
) -> dict[str, Any]:
    if request is not None:
        host = (request.client.host if request.client else "").strip()
        if host != "testclient":
            try:
                addr = ipaddress.ip_address(host)
                is_local = (getattr(addr, "ipv4_mapped", None) or addr).is_loopback
            except ValueError:
                is_local = False
            if not is_local:
                return {"selected_path": "", "picker_unavailable": True}

    def _run_picker() -> str | None:
        root = None
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)

            default_title = "选择模型文件"
            default_filetypes = [("所有文件 (*.*)", "*.*")]
            title, filetypes = _NATIVE_FILE_PICKER_CONFIG.get(req.file_type, (default_title, default_filetypes))

            init_dir = req.initial_dir if req.initial_dir and os.path.exists(req.initial_dir) else None
            if req.file_type == "directory":
                selected = filedialog.askdirectory(title="选择 GPT-SoVITS 引擎目录", initialdir=init_dir, mustexist=True)
            else:
                selected = filedialog.askopenfilename(title=title, filetypes=filetypes, initialdir=init_dir)
            return selected or ""
        except Exception as err:
            logger.warning("Native file dialog failed or unavailable: %s", err)
            return None
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
            root = None
            # A dialog exception can retain this frame via its traceback.
            # Drop the interpreter reference on the owning thread immediately.

    path = await asyncio.wrap_future(_NATIVE_PICKER_EXECUTOR.submit(_run_picker))
    if path is None:
        # Tell a dialog that could not open apart from one the user cancelled.
        return {"selected_path": "", "picker_unavailable": True}
    return {"selected_path": path}


# ============================================================================
# Model Scanning (thread-offloaded + TTL cached)
# ============================================================================

_scan_cache: dict[str, Any] = {}
_SCAN_TTL_SECONDS = 60.0
_SCAN_EXCLUDED_DIRS = frozenset({
    ".git",
    ".local",
    "_scratch",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "runtime",
    ".pytest_cache",
    ".pytest_basetemp",
    ".mypy_cache",
    ".ruff_cache",
    "pretrained_models",
    "g2pwmodel",
    "uvr5_weights",
    # GPT-SoVITS training output: intermediate D_/G_ checkpoints the engine
    # cannot load and thousands of resampled training slices.
    "logs",
})

_SYNTH_AUDIO_FILENAME_PATTERN = GENERATED_AUDIO_NAME


def _is_path_or_subpath_of_any(path: Path, targets: set[Path]) -> bool:
    try:
        resolved = path.resolve()
        for target in targets:
            if resolved == target or resolved.is_relative_to(target):
                return True
    except (OSError, ValueError):
        pass
    return False


def _discover_gpt_sovits_roots() -> list[str]:
    """Builds candidate GPT-SoVITS install roots from env + known layouts."""
    return [str(p) for p in discover_gpt_sovits_roots(get_settings().project_root)]


_SCAN_LIST_LIMIT = 50


def _scan_models_sync() -> dict[str, Any]:
    """Blocking filesystem scan for weights & reference audio (worker thread)."""
    settings = get_settings()
    # The user's own data/, audio/ and character packs come first: only the first 50 of each
    # kind are listed, and an engine's training folders can hold hundreds.
    candidate_roots: list[str] = []
    for root in (
        str(settings.data_dir),
        str(settings.audio_dir),
        str(settings.characters_dir),
        *_discover_gpt_sovits_roots(),
        str(settings.project_root),
    ):
        if root not in candidate_roots and os.path.isdir(root):
            candidate_roots.append(root)

    excluded_cache_dirs: set[Path] = set()
    for p in (
        settings.audio_dir / "cache",
        settings.audio_dir / "favorites",
        settings.audio_dir / "music",
        settings.data_dir / "engine_cache",
        settings.data_dir / "deleted_characters",
        # Backups of overwritten packs; the next overwrite of that pack deletes them.
        settings.data_dir / "replaced_characters",
    ):
        try:
            excluded_cache_dirs.add(p.resolve())
        except (OSError, ValueError):
            pass

    target_audio_dir: Path | None = None
    try:
        target_audio_dir = settings.audio_dir.resolve()
    except (OSError, ValueError):
        pass

    gpt_weights: list[dict[str, Any]] = []
    sovits_weights: list[dict[str, Any]] = []
    audio_files: list[dict[str, Any]] = []
    seen = set()
    # data_dir and audio_dir normally live under project_root (and engine
    # roots can nest), so the same directory would be walked several times.
    visited_dirs: set[str] = set()

    for root_dir in candidate_roots:
        if not os.path.isdir(root_dir):
            continue
        if _is_path_or_subpath_of_any(Path(root_dir), excluded_cache_dirs):
            continue
        try:
            for root, dirs, filenames in os.walk(root_dir):
                try:
                    resolved_root: Path | None = Path(root).resolve()
                except (OSError, ValueError):
                    resolved_root = None
                if resolved_root is not None:
                    visit_key = os.path.normcase(str(resolved_root))
                    if visit_key in visited_dirs:
                        dirs[:] = []
                        continue
                    visited_dirs.add(visit_key)

                # Skip venvs, repos, caches and built-in non-character model directories.
                dirs[:] = [
                    d for d in dirs
                    if d.lower() not in _SCAN_EXCLUDED_DIRS
                    and not _is_path_or_subpath_of_any(Path(root, d), excluded_cache_dirs)
                ]

                is_in_audio_dir = False
                if target_audio_dir and resolved_root is not None:
                    is_in_audio_dir = (
                        resolved_root == target_audio_dir
                        or resolved_root.is_relative_to(target_audio_dir)
                    )

                for fname in filenames:
                    if is_in_audio_dir and _SYNTH_AUDIO_FILENAME_PATTERN.match(fname):
                        continue

                    ext = os.path.splitext(fname)[1].lower()
                    full_path = os.path.normpath(os.path.join(root, fname))
                    norm_key = os.path.normcase(full_path)
                    if norm_key in seen:
                        continue
                    seen.add(norm_key)

                    if ext == ".ckpt":
                        gpt_weights.append({"name": fname, "path": full_path})
                    elif ext == ".pth":
                        sovits_weights.append({"name": fname, "path": full_path})
                    elif ext in (".wav", ".ogg", ".mp3", ".flac"):
                        audio_files.append({"name": fname, "path": full_path})
        except OSError:
            continue

    found = {"gpt_weights": gpt_weights, "sovits_weights": sovits_weights, "audio_files": audio_files}
    return {
        **{key: items[:_SCAN_LIST_LIMIT] for key, items in found.items()},
        # How many of each kind were found but not listed, so the page can say so.
        "hidden": {key: len(items) - _SCAN_LIST_LIMIT for key, items in found.items() if len(items) > _SCAN_LIST_LIMIT},
    }


@router.get(
    "/scan-models",
    summary="Auto-Scan Discovered Models & Audios",
    description="Scans standard GPT-SoVITS and data directories for model weights and audio samples. Results cached 60s.",
)
async def scan_discovered_models():
    now = time.monotonic()
    generation = _scan_cache.get("generation", 0)
    cached = _scan_cache.get("result")
    if cached is not None and now - cached[0] < _SCAN_TTL_SECONDS:
        return cached[1]

    result = await asyncio.to_thread(_scan_models_sync)
    if _scan_cache.get("generation", 0) == generation:
        _scan_cache["result"] = (now, result)
    return result
