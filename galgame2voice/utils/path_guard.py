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
from typing import Any, Sequence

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


def _resolve_package_audio_file(pkg: object, filename: str) -> Path | None:
    folder = getattr(pkg, "folder", None)
    if folder is not None:
        ref_cand = Path(folder) / "refs" / filename
        if ref_cand.is_file():
            return ref_cand
    manifest = getattr(pkg, "manifest", None)
    for emo in (getattr(manifest, "emotions", None) or {}).values():
        if Path(emo.audio).name == filename:
            resolve_fn = getattr(pkg, "resolve_audio_path", None)
            resolved = resolve_fn(emo.audio) if callable(resolve_fn) else None
            if resolved and resolved.is_file():
                return resolved
    pkg_id = str(getattr(pkg, "id", "")).lower()
    pkg_name = str(getattr(pkg, "name", ""))
    if filename == "nat002_032.ogg" and ("natsume" in pkg_id or "夏目" in pkg_name) and folder is not None:
        ref_cand = Path(folder) / "refs" / "gentle.ogg"
        if ref_cand.is_file():
            return ref_cand
    return None


def _search_character_packages_for_audio(raw: str, filename: str) -> Path | None:
    """Resolve a legacy reference only when package ownership is unambiguous."""
    try:
        from galgame2voice.services.character_manager import get_character_manager
        mgr = get_character_manager()
        raw_segments = [seg for seg in raw.replace("\\", "/").split("/") if seg]
        lower_segments = [seg.lower() for seg in raw_segments]
        # "default" is a common folder name (C:/Users/Default), not the default package.
        reserved_segments = {"audio", "references", "characters", "refs", "default"}

        matched_packages: dict[str, object] = {}
        if hasattr(mgr, "get_character"):
            for seg in raw_segments[:-1]:
                if seg.lower() in reserved_segments:
                    continue
                pkg = mgr.get_character(seg)
                if pkg is not None and getattr(pkg, "is_valid", True):
                    matched_packages[str(pkg.id)] = pkg

        if lower_segments == ["audio", "nat002_032.ogg"]:
            for pkg in mgr.get_available_characters():
                if "natsume" in pkg.id.lower() or "夏目" in pkg.name:
                    matched_packages[str(pkg.id)] = pkg

        if len(matched_packages) == 1:
            return _resolve_package_audio_file(next(iter(matched_packages.values())), filename)
        if len(matched_packages) > 1:
            return None

        if lower_segments and lower_segments[0] == "refs":
            available = list(mgr.get_available_characters())
            if len(available) == 1:
                return _resolve_package_audio_file(available[0], filename)
            defaults = [
                pkg for pkg in available
                if getattr(getattr(pkg, "manifest", None), "is_default", False)
            ]
            if len(defaults) == 1:
                return _resolve_package_audio_file(defaults[0], filename)
    except (AttributeError, KeyError, OSError):
        pass
    return None


def find_moved_engine_file(path: str | Path) -> Path | None:
    """
    The file a missing path pointed at in a GPT-SoVITS engine folder that has since
    moved: the engine folder (with the install beside it, or the old install it sits
    in) was moved or the engine re-selected after an upgrade. Matches the part of the
    path after a folder named like a current engine folder, so paths that never
    pointed into an engine folder stay unresolved.
    """
    raw = str(path or "").strip().strip("\"'")
    if not raw:
        return None
    parts = Path(raw).parts
    if ".." in parts:
        return None
    try:
        for root in discover_gpt_sovits_roots():
            name = root.name.casefold()
            for index in range(len(parts) - 2, -1, -1):
                if parts[index].casefold() == name and (cand := root.joinpath(*parts[index + 1:])).is_file():
                    return cand
    except (OSError, ValueError):
        pass
    return None


def resolve_existing_audio_path(
    path: str | Path,
    *,
    allow_package_search: bool = True,
) -> Path | None:
    """
    Resolves a reference audio path across canonical bases and installed packages in order:
    absolute path, project_root-relative, audio_dir-relative, characters_dir-relative,
    the same file in a moved engine folder, and fallback search across installed
    character packages.
    Returns the first existing file, or None if it cannot be resolved.
    Does not enforce containment: reference audio legitimately lives in
    external directories (e.g. game voice packs on another drive).

    :param allow_package_search: If True (default), allows fallback heuristic search
        across installed character packages for legacy audio paths. If False, only
        disables legacy package guessing while leaving all explicit canonical locations
        (absolute paths, project_root, audio_dir, characters_dir) fully functional.
    """
    raw = str(path or "").strip().strip("\"'")
    if not raw:
        return None
    p = Path(raw)
    try:
        if p.is_absolute() and p.is_file():
            return p
        settings = get_settings()
        char_dir = getattr(settings, "characters_dir", None)
        if char_dir is None and hasattr(settings, "project_root"):
            char_dir = settings.project_root / "characters"

        bases = [settings.project_root, Path(settings.audio_dir)]
        if char_dir is not None:
            bases.append(Path(char_dir))

        for base in bases:
            cand = base / p
            if cand.is_file():
                return cand

        moved = find_moved_engine_file(raw)
        if moved is not None:
            return moved

        if not allow_package_search:
            return None

        # Check if an installed character package contains this reference file
        return _search_character_packages_for_audio(raw, p.name)
    except OSError:
        return None


def resolve_explicit_audio_path(
    ref_audio: str | Path | None,
    pkg: Any | None = None,
    other_folders: set[Path] | None = None,
    *,
    exclude_packages_when_unowned: bool = False,
) -> Path | None:
    """Resolves an audio path from explicit locations only (absolute, project_root, audio_dir, or pkg.folder).

    Never falls back to fuzzy/legacy searches across other character packages.
    """
    raw = str(ref_audio or "").strip().strip("\"'")
    if not raw:
        return None
    try:
        p = Path(raw)
        settings = get_settings()
        bases: list[Path] = []
        if p.is_absolute():
            bases.append(p)
        else:
            bases.extend([settings.project_root / p, Path(settings.audio_dir) / p])
            if pkg is not None and getattr(pkg, "folder", None):
                bases.append(Path(pkg.folder) / p)

        if other_folders is None and (pkg is not None or exclude_packages_when_unowned):
            try:
                from galgame2voice.services.character_manager import get_character_manager
                mgr = get_character_manager()
                if hasattr(mgr, "get_available_characters"):
                    pkg_id = getattr(pkg, "id", None)
                    other_folders = {
                        Path(other.folder).resolve()
                        for other in mgr.get_available_characters()
                        if getattr(other, "folder", None) and getattr(other, "id", None) != pkg_id
                    }
            except Exception:
                other_folders = set()

        for cand_path in bases:
            cand = cand_path.resolve()
            if cand.is_file():
                if other_folders and any(cand == of or cand.is_relative_to(of) for of in other_folders):
                    continue
                return cand
    except (OSError, ValueError):
        pass
    return None


def resolve_weight_file_path(path: str) -> str:
    """
    Absolutizes a model-weight path so the engine can load it regardless of its own
    working directory. Tries, in order: absolute as-is, project_root-relative, any
    authorized root (incl. the discovered GPT-SoVITS dir), then the same file in a
    moved engine folder. Returns the original string when nothing exists on disk
    (engine will attempt it relative to its cwd).
    """
    raw = str(path or "").strip().strip("\"'")
    if not raw:
        return raw
    p = Path(raw)
    try:
        if p.is_absolute():
            if p.is_file():
                return raw
        else:
            settings = get_settings()
            cand = settings.project_root / p
            if cand.is_file():
                return str(cand)
            for root in get_authorized_roots(include_sovits=True):
                cand = root / p
                if cand.is_file():
                    return str(cand)
        moved = find_moved_engine_file(raw)
        if moved is not None:
            return str(moved)
    except OSError:
        pass
    return raw


def is_missing_character_file(path: str, *, settings: Any | None = None) -> bool:
    """A reference that lived under characters/ and is no longer there."""
    raw = path.strip().strip("\"'")
    if not raw:
        return False
    cfg = settings if settings is not None else get_settings()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = cfg.project_root / candidate
    try:
        resolved = candidate.resolve()
        root = cfg.characters_dir.resolve()
    except OSError:
        return False
    if resolved != root and not resolved.is_relative_to(root):
        return False
    return not resolved.is_file()


def to_project_relative_path(path: str | Path) -> str:
    """
    Normalizes a path for storage so voice profiles stay portable across machines:
    paths under project_root are stored project_root-relative (POSIX separators),
    everything else is returned unchanged.
    """
    raw = str(path or "").strip().strip("\"'")
    if not raw:
        return raw
    p = Path(raw)
    try:
        settings = get_settings()
        root = settings.project_root.resolve()
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        if resolved == root or resolved.is_relative_to(root):
            return resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        pass
    return raw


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
    "is_missing_character_file",
    "to_project_relative_path",
]
