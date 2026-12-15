"""
Native file-dialog and model-discovery scanning routes for the voice router.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import logging
import os
from pathlib import Path
import time
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from galgame2voice.services.audio_artifacts import GENERATED_AUDIO_NAME

logger = logging.getLogger("galgame2voice.routers.voice")
router = APIRouter()

_NATIVE_PICKER_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="native-picker")


def _voice_module():
    import galgame2voice.routers.voice as voice_mod

    return voice_mod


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
    voice_mod = _voice_module()
    return [str(p) for p in voice_mod.discover_gpt_sovits_roots(voice_mod.get_settings().project_root)]


_SCAN_LIST_LIMIT = 50


def _scan_models_sync() -> dict[str, Any]:
    """Blocking filesystem scan for weights & reference audio (worker thread)."""
    voice_mod = _voice_module()
    settings = voice_mod.get_settings()
    # The user's own data/ and audio/ come first: only the first 50 of each
    # kind are listed, and an engine's training folders can hold hundreds.
    candidate_roots: list[str] = []
    for root in (
        str(settings.data_dir),
        str(settings.audio_dir),
        *voice_mod._discover_gpt_sovits_roots(),
        str(settings.project_root),
    ):
        if root not in candidate_roots and os.path.isdir(root):
            candidate_roots.append(root)

    excluded_cache_dirs: set[Path] = set()
    for p in (
        settings.audio_dir / "cache",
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
            for root, dirs, filenames in voice_mod.os.walk(root_dir):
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
    voice_mod = _voice_module()
    now = time.monotonic()
    generation = voice_mod._scan_cache.get("generation", 0)
    cached = voice_mod._scan_cache.get("result")
    if cached is not None and now - cached[0] < _SCAN_TTL_SECONDS:
        return cached[1]

    result = await asyncio.to_thread(voice_mod._scan_models_sync)
    if voice_mod._scan_cache.get("generation", 0) == generation:
        voice_mod._scan_cache["result"] = (now, result)
    return result
