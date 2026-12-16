"""Package discovery and validation helpers for character package import."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from fastapi import HTTPException

from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services.character_archive_extract import (
    _ILLEGAL_FOLDER_CHARS_RE,
    _WINDOWS_RESERVED_NAMES,
)
from galgame2voice.services.character_behavior import (
    BEHAVIOR_FILENAME,
    validate_behavior_file,
)
from galgame2voice.services.character_manager import (
    CharacterManager,
    CharacterPackage,
)
from galgame2voice.services.character_package_staging import _manifest_display_name

MAX_PACKAGE_DISCOVERY_DEPTH = 3

NO_PACKAGE_FOUND_DETAIL = "没有找到角色包：需要包含 manifest.json 的文件夹"

logger = logging.getLogger("galgame2voice.services.character_package_import")


def _package_missing_voice_weights(pkg: CharacterPackage) -> bool:
    """True when GPT or SoVITS does not resolve to a file the catalog accepts."""
    missing = CharacterManager._weight_needs_healing
    return missing(pkg.resolve_weight_path("gpt_weights")) or missing(pkg.resolve_weight_path("sovits_weights"))


def _package_import_meta(pkg: CharacterPackage) -> tuple[bool, bool]:
    """Returns (missing_voice_weights, has_behavior) for an imported character package."""
    return (
        _package_missing_voice_weights(pkg),
        (pkg.folder / BEHAVIOR_FILENAME).is_file(),
    )


def _sanitize_staged_behavior_files(staged: list[tuple[str, Path]]) -> list[str]:
    """Validates and normalizes optional root ``behavior.json`` in each staged package.

    Matching runtime semantics, an invalid or oversized ``behavior.json`` does not block
    importing the character package: it is removed from staging with a non-fatal warning.
    Valid files are canonicalized to lowercase ``behavior.json``.
    """
    warnings: list[str] = []
    for folder_name, src_dir in staged:
        resolved_dir = src_dir.resolve()
        try:
            matching_entries = [
                entry
                for entry in resolved_dir.iterdir()
                if entry.name.lower() == BEHAVIOR_FILENAME and (entry.is_file() or entry.is_symlink())
            ]
        except OSError:
            continue
        if not matching_entries:
            continue

        cfg, behavior_path, behavior_err = validate_behavior_file(resolved_dir)
        display_label = _manifest_display_name(resolved_dir) or folder_name

        if behavior_err is not None or cfg is None or behavior_path is None:
            for entry in matching_entries:
                try:
                    if entry.parent.resolve() == resolved_dir:
                        entry.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("移除无效 behavior.json 失败 (%s): %s", entry, exc)
            reason = behavior_err or "格式无效"
            logger.warning("导入角色包「%s」时跳过无效的 behavior.json：%s", display_label, reason)
            warnings.append(f"角色包「{display_label}」的 behavior.json 无效，已跳过（{reason}）。")
            continue

        canonical = resolved_dir / BEHAVIOR_FILENAME
        # Remove secondary case-variant duplicates on case-sensitive filesystems.
        for entry in matching_entries:
            if entry.name != behavior_path.name and entry.parent.resolve() == resolved_dir:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
        if behavior_path.name != BEHAVIOR_FILENAME:
            # Two-step rename works cleanly on both case-insensitive (Windows/macOS) and case-sensitive OSes.
            tmp_rename = resolved_dir / f".{BEHAVIOR_FILENAME}.{os.getpid()}.tmp"
            try:
                os.replace(behavior_path, tmp_rename)
                os.replace(tmp_rename, canonical)
            except OSError as exc:
                logger.warning("规范化 behavior.json 文件名失败 (%s): %s", behavior_path, exc)
                if tmp_rename.exists() and not canonical.exists():
                    try:
                        os.replace(tmp_rename, behavior_path)
                    except OSError:
                        pass
    return warnings


def _missing_package_detail(filename: str) -> str:
    name = filename.strip().lower()
    if name.endswith((".zip", ".tar", ".tgz", ".tar.gz")):
        return "这个压缩包里没有 manifest.json"
    return NO_PACKAGE_FOUND_DETAIL


def _resolve_folder_name(raw_name: str, pkg_dir: Path | None = None) -> str:
    base = (raw_name or "").replace("\\", "/").strip("/").rsplit("/", 1)[-1].strip()
    if pkg_dir is not None:
        for ext in (".tar.gz", ".zip", ".tar", ".tgz"):
            if base.lower().endswith(ext):
                base = base[: -len(ext)]
                break
        if not base.strip(". "):
            try:
                raw = json.loads(read_manifest_text(pkg_dir / "manifest.json"))
                base = next(
                    (
                        raw[k]
                        for k in ("id", "name")
                        if isinstance(raw, dict) and isinstance(raw.get(k), str) and raw[k].strip()
                    ),
                    "",
                )
            except Exception:
                base = ""
    cleaned = _ILLEGAL_FOLDER_CHARS_RE.sub("_", base.strip()).strip(". ")[:100].rstrip(". ")
    if not cleaned or cleaned in {".", ".."}:
        return "character_package"
    return f"_{cleaned}" if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES else cleaned


def _is_portrait_manifest(cur_dir: Path, manifest_file: Path, depth: int) -> bool:
    if depth == 0 or cur_dir.name.lower() != "portrait":
        return False
    try:
        raw = json.loads(read_manifest_text(manifest_file))
        return isinstance(raw, dict) and ("sprites" in raw or "costumes" in raw) and "emotions" not in raw
    except Exception:
        return False


def discover_extracted_packages(extract_dir: Path, *, filename: str = "") -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    saw_background_pack = False

    def _walk(cur_dir: Path, depth: int) -> None:
        nonlocal saw_background_pack
        manifest_file = cur_dir / "manifest.json"
        if manifest_file.is_file() and not _is_portrait_manifest(cur_dir, manifest_file, depth):
            try:
                raw = json.loads(read_manifest_text(manifest_file))
            except Exception:
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("backgrounds"), list) and "emotions" not in raw:
                saw_background_pack = True
                return
            found.append(
                (_resolve_folder_name(filename, cur_dir) if depth == 0 else _resolve_folder_name(cur_dir.name), cur_dir)
            )
            return
        if depth >= MAX_PACKAGE_DISCOVERY_DEPTH:
            return
        for child in sorted(cur_dir.iterdir(), key=lambda p: p.name):
            if child.is_dir() and not child.is_symlink() and child.name != "__MACOSX":
                _walk(child, depth + 1)

    _walk(extract_dir, 0)
    if not found and saw_background_pack:
        raise HTTPException(
            422,
            "这是背景包，不是角色包；请把背景包文件夹放进程序目录下的 backgrounds 文件夹，无需重启程序，刷新网页即可。",
        )
    if not found:
        raise HTTPException(422, _missing_package_detail(filename))
    seen: set[str] = set()
    for folder_name, _ in found:
        if folder_name in seen:
            raise HTTPException(422, f"导入内容中包含多个同名角色包文件夹「{folder_name}」，请重命名后重试。")
        seen.add(folder_name)
    return found
