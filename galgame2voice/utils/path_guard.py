"""
Path Traversal and File Boundary Guard for galgame2voice.
Ensures all user-provided or API-received audio paths and voice profile references
are strictly bounded within authorized directories (audio_dir, data_dir, project_root),
rejecting path traversal attempts, symlink escapes, UNC paths, and Windows device names.
"""

import glob
import os
import re
import urllib.parse
from pathlib import Path
from typing import Sequence

from galgame2voice.config import get_settings


class PathTraversalError(ValueError):
    """Raised when a path attempts directory traversal or escapes authorized boundaries."""


# Windows DOS Device Names (CON, PRN, AUX, NUL, COM1-9, LPT1-9)
_DEVICE_NAME_REGEX = re.compile(
    r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$",
    re.IGNORECASE,
)

# Traversal signature patterns in raw strings
_TRAVERSAL_STRING_REGEX = re.compile(
    r"(?:^|[\\/])\.\.(?:[\\/]|$)|%2e%2e|%2f|%5c",
    re.IGNORECASE,
)


def is_windows_device_name(name: str) -> bool:
    """Checks if filename matches a reserved Windows device name (e.g., CON, NUL, AUX.wav)."""
    if not name:
        return False
    clean_name = os.path.basename(name).strip()
    return bool(_DEVICE_NAME_REGEX.match(clean_name))


def contains_traversal_payload(raw_path: str, *, allow_unc: bool = False) -> bool:
    """
    Detects directory traversal sequences, URL encoding tricks, null bytes,
    and (unless allow_unc) UNC paths in user-provided path strings.
    """
    if not raw_path:
        return False

    # 1. Null byte injection
    if "\x00" in raw_path:
        return True

    # 2. URL-decoded traversal
    try:
        decoded = urllib.parse.unquote(raw_path)
    except Exception:
        decoded = raw_path

    for test_str in (raw_path, decoded):
        if "\x00" in test_str:
            return True
        clean = re.sub(r"^[\s\"']+|[\s\"']+$", "", test_str)
        # UNC paths (\\server\share or //server/share)
        if not allow_unc and clean.startswith((r"\\", "//", "/\\", r"\/")):
            return True
        # .. segments
        if ".." in clean:
            parts = re.split(r"[\\/]+", clean)
            if ".." in parts:
                return True
        if _TRAVERSAL_STRING_REGEX.search(clean):
            return True

    return False


def _env_sovits_dir(project_root: Path) -> Path | None:
    """GPT_SOVITS_DIR read the way the launcher reads it.

    The launcher strips spaces and quotes (set GPT_SOVITS_DIR="D:\\GPT-SoVITS" keeps
    them on Windows) and resolves a relative folder against the program folder.
    Reading the raw value here made the engine start but left its weights out of
    the model list and its reference clips outside the allowed folders.
    """
    raw = os.environ.get("GPT_SOVITS_DIR")
    value = raw.strip().strip("\"'") if raw else ""
    if not value:
        return None
    try:
        directory = Path(value).expanduser()
        if not directory.is_absolute():
            directory = project_root / directory
        return directory.resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def get_effective_sovits_dir(project_root: Path | None = None) -> Path | None:
    """
    Returns the resolved Path of the explicitly configured GPT-SoVITS directory,
    checking the sovits_dir.txt hint first, then the GPT_SOVITS_DIR environment variable.
    Returns None if not configured or if the directory does not exist.
    """
    settings = get_settings()
    default_root = settings.project_root.resolve()
    p_root = Path(project_root).resolve() if project_root is not None else default_root

    from galgame2voice.services.sovits_installation import read_sovits_directory

    if project_root is not None and p_root != default_root:
        sovits_txt = p_root / "data" / "sovits_dir.txt"
        if not sovits_txt.is_file():
            sovits_txt = getattr(settings, "data_dir", p_root / "data") / "sovits_dir.txt"
    else:
        sovits_txt = getattr(settings, "data_dir", p_root / "data") / "sovits_dir.txt"
        if not sovits_txt.is_file():
            sovits_txt = p_root / "data" / "sovits_dir.txt"

    if sovits_txt.is_file():
        try:
            target_dir = read_sovits_directory(p_root, sovits_txt)
            if target_dir is not None and target_dir.is_dir():
                return target_dir.resolve()
        except (OSError, UnicodeError, ValueError):
            pass

    cand = _env_sovits_dir(p_root)
    try:
        if cand is not None and cand.is_dir():
            return cand
    except OSError:
        pass

    return None


def discover_gpt_sovits_roots(project_root: Path | None = None) -> list[Path]:
    """
    Discovers candidate GPT-SoVITS installation directories across:
    1. Explicitly configured directories via sovits_dir.txt and GPT_SOVITS_DIR (if valid).
    2. project_root / "GPT-SoVITS" (if exists).
    3. project_root.parent and project_root matching "GPT-SoVITS*" and its child "GPT-SoVITS*".
    4. Windows drive roots C:, D:, E:, F: matching "GPT-SoVITS*" and its child "GPT-SoVITS*".
    Returns deduplicated resolved Paths.
    """
    settings = get_settings()
    p_root = Path(project_root).resolve() if project_root is not None else settings.project_root.resolve()
    roots: list[Path] = []

    def _add_cand(cand_path: Path | str) -> None:
        try:
            p = Path(cand_path).resolve()
            if p.is_dir() and p not in roots:
                roots.append(p)
        except (OSError, ValueError):
            pass

    # 1. Configured GPT-SoVITS directories (sovits_dir.txt hint and GPT_SOVITS_DIR env)
    effective = get_effective_sovits_dir(p_root)
    if effective is not None:
        _add_cand(effective)
    env_sovits = _env_sovits_dir(p_root)
    if env_sovits is not None:
        _add_cand(env_sovits)

    # 2. project_root / "GPT-SoVITS"
    _add_cand(p_root / "GPT-SoVITS")

    # 3. project_root.parent and project_root (single layer and one nested layer)
    scan_bases: list[Path] = []
    try:
        if p_root.parent and p_root.parent != p_root:
            scan_bases.append(p_root.parent)
    except (ValueError, OSError):
        pass
    if p_root not in scan_bases:
        scan_bases.append(p_root)

    for base in scan_bases:
        try:
            if base.is_dir():
                for cand in base.glob("GPT-SoVITS*"):
                    if cand.is_dir():
                        _add_cand(cand)
                        try:
                            for nested in cand.glob("GPT-SoVITS*"):
                                if nested.is_dir():
                                    _add_cand(nested)
                        except OSError:
                            pass
        except OSError:
            pass

    # 4. Windows drives C:\, D:\, E:\, F:\ (single layer and one nested layer)
    for drive in ("C", "D", "E", "F"):
        for pattern in (rf"{drive}:\GPT-SoVITS*\GPT-SoVITS*", rf"{drive}:\GPT-SoVITS*"):
            try:
                for match in glob.glob(pattern):
                    _add_cand(match)
            except OSError:
                pass

    return roots


def get_authorized_roots(
    custom_roots: Sequence[str | Path] | None = None,
    include_sovits: bool = True,
) -> list[Path]:
    """
    Returns resolved absolute paths of all authorized system directories:
    audio_dir, data_dir, project_root, optionally discovered GPT-SoVITS directories,
    and any custom roots provided.
    """
    settings = get_settings()
    roots: list[Path] = [
        settings.audio_dir.resolve(),
        settings.data_dir.resolve(),
        settings.project_root.resolve(),
    ]

    if include_sovits:
        for sovits_root in discover_gpt_sovits_roots(settings.project_root):
            if sovits_root not in roots:
                roots.append(sovits_root)

    if custom_roots:
        for r in custom_roots:
            try:
                p = Path(r).resolve()
                if p not in roots:
                    roots.append(p)
            except (OSError, ValueError, TypeError):
                pass

    return roots


def validate_path_containment(
    path: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
    base_dir: str | Path | None = None,
) -> Path:
    """
    Validates that a path is strictly contained within authorized root directories.
    Dereferences symlinks (via Path.resolve) to prevent symlink escape attacks.
    Raises PathTraversalError if traversal or out-of-bounds access is detected.
    Returns canonical resolved Path.
    """
    str_path = str(path).strip()
    if not str_path:
        raise PathTraversalError("Path cannot be empty")

    if contains_traversal_payload(str_path, allow_unc=True):
        raise PathTraversalError(f"Directory traversal sequence detected in '{str_path}'")

    if is_windows_device_name(str_path):
        raise PathTraversalError(f"Reserved Windows device name not allowed: '{str_path}'")

    roots = [Path(r).resolve() for r in (allowed_roots or get_authorized_roots())]
    raw_p = Path(str_path)

    # On a mapped network drive or \\NAS\share install every folder resolves to
    # \\server\share\..., so a UNC path is fine when it already names a place in
    # an authorised folder. Checked before resolve(), which contacts the server.
    if contains_traversal_payload(str_path) and not (
        raw_p.is_absolute() and any(raw_p == root or raw_p.is_relative_to(root) for root in roots)
    ):
        raise PathTraversalError(f"Directory traversal sequence detected in '{str_path}'")

    # If relative, anchor to base_dir (or audio_dir / project_root)
    if not raw_p.is_absolute():
        if base_dir is not None:
            candidate = (Path(base_dir) / raw_p).resolve()
        else:
            # Check if relative path exists under audio_dir first, then project_root
            settings = get_settings()
            cand_audio = (settings.audio_dir / raw_p).resolve()
            cand_root = (settings.project_root / raw_p).resolve()
            if cand_audio.exists():
                candidate = cand_audio
            elif cand_root.exists():
                candidate = cand_root
            else:
                candidate = cand_audio
    else:
        candidate = raw_p.resolve()

    # Check device names on resolved filename
    if is_windows_device_name(candidate.name):
        raise PathTraversalError(f"Resolved path targets reserved Windows device name: '{candidate.name}'")

    # Verify canonical path is inside at least one authorized root
    is_contained = any(
        candidate == root or candidate.is_relative_to(root)
        for root in roots
    )

    if not is_contained:
        raise PathTraversalError(
            f"Access denied: path '{str_path}' resolves to '{candidate}', "
            f"which is outside authorized boundaries: {[str(r) for r in roots]}"
        )

    return candidate


def validate_voice_profile_paths(
    gpt_weights_path: str | None = None,
    sovits_weights_path: str | None = None,
    ref_audio_path: str | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> None:
    """
    Validates all file path references for a voice profile (weights and reference audio).
    Raises PathTraversalError if any reference attempts traversal or boundary escape.
    """
    roots = allowed_roots or get_authorized_roots(include_sovits=True)

    # Weights paths validation
    for p_val in (gpt_weights_path, sovits_weights_path):
        if p_val:
            validate_path_containment(p_val, allowed_roots=roots)

    # Reference audio path validation
    if ref_audio_path:
        validate_path_containment(ref_audio_path, allowed_roots=roots)


from galgame2voice.utils.audio_path_resolver import (  # noqa: E402
    _resolve_package_audio_file,  # noqa: F401
    _search_character_packages_for_audio,  # noqa: F401
    find_moved_engine_file,
    resolve_existing_audio_path,
    resolve_explicit_audio_path,
    resolve_weight_file_path,
    to_project_relative_path,
)

__all__ = [
    "PathTraversalError",
    "is_windows_device_name",
    "contains_traversal_payload",
    "get_effective_sovits_dir",
    "discover_gpt_sovits_roots",
    "get_authorized_roots",
    "validate_path_containment",
    "validate_voice_profile_paths",
    "find_moved_engine_file",
    "resolve_existing_audio_path",
    "resolve_explicit_audio_path",
    "resolve_weight_file_path",
    "to_project_relative_path",
]
