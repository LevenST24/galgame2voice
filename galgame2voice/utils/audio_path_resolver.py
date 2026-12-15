"""
Audio, weight, and moved-engine path resolution helpers for galgame2voice.
"""

from pathlib import Path
from typing import Any

def _path_guard():
    from galgame2voice.utils import path_guard
    return path_guard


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
        for root in _path_guard().discover_gpt_sovits_roots():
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
        settings = _path_guard().get_settings()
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

        moved = _path_guard().find_moved_engine_file(raw)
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
        settings = _path_guard().get_settings()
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
            settings = _path_guard().get_settings()
            cand = settings.project_root / p
            if cand.is_file():
                return str(cand)
            for root in _path_guard().get_authorized_roots(include_sovits=True):
                cand = root / p
                if cand.is_file():
                    return str(cand)
        moved = _path_guard().find_moved_engine_file(raw)
        if moved is not None:
            return str(moved)
    except OSError:
        pass
    return raw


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
        settings = _path_guard().get_settings()
        root = settings.project_root.resolve()
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        if resolved == root or resolved.is_relative_to(root):
            return resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        pass
    return raw
