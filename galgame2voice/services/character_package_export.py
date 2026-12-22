"""Portable character package (.zip) exporter for /api/characters/{character_id}/export."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import tempfile
from typing import IO, Any
import zipfile

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.builtin_characters import is_builtin_profile
from galgame2voice.services.character_behavior import (
    BEHAVIOR_FILENAME,
    validate_behavior_file,
)
from galgame2voice.services.character_manager import CharacterManager, get_character_manager
from galgame2voice.services.character_package import _match_path_ignoring_case
from galgame2voice.services.character_package_manifest import (
    _build_normalized_manifest as _build_normalized_manifest,
    _is_windows_drive_path as _is_windows_drive_path,
    _load_existing_manifest as _load_existing_manifest,
    _load_system_prompt_fallback as _load_system_prompt_fallback,
    _normalize_relative_asset_ref as _normalize_relative_asset_ref,
    _sanitize_ascii_stem as _sanitize_ascii_stem,
    _sanitize_utf8_stem as _sanitize_utf8_stem,
    build_content_disposition as build_content_disposition,
    build_download_filenames as build_download_filenames,
    WEIGHT_FIELDS,
    resolve_pack_weight,
)
from galgame2voice.services.chat_pipelines.context_builder import _is_lookalike_voice

logger = logging.getLogger("galgame2voice.services.character_package_export")

MAX_EXPORT_FILES = 50_000
MAX_EXPORT_UNCOMPRESSED_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB (matches import ceiling)
EXPORT_READ_CHUNK_BYTES = 64 * 1024  # 64 KiB
_DETERMINISTIC_ZIP_DATE = (1980, 1, 1, 0, 0, 0)

_IGNORED_DIR_NAMES = frozenset({
    "__pycache__",
    "__macosx",
    ".git",
    ".svn",
    ".hg",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".idea",
    ".vscode",
    "node_modules",
})

_IGNORED_FILE_NAMES = frozenset({
    ".ds_store",
    "thumbs.db",
    "desktop.ini",
    ".gitignore",
    ".gitattributes",
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    "secrets.json",
    "credentials.json",
    "api_keys.json",
    "tokens.json",
    "memories.json",
    "chat_history.json",
    "history.json",
})

_IGNORED_FILE_SUFFIXES = frozenset({
    ".pyc",
    ".pyo",
    ".tmp",
    ".swp",
    ".swo",
    ".bak",
    ".orig",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
    ".sqlite-wal",
    ".sqlite-shm",
    ".env",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
})


class CharacterExportError(Exception):
    """Base domain error for character package export failures."""


class CharacterExportNotFoundError(CharacterExportError):
    """Raised when the requested character does not exist."""


class CharacterExportUnsafePackError(CharacterExportError):
    """Raised when a character pack contains symlinks or escapes the characters root."""


class CharacterExportTooLargeError(CharacterExportError):
    """Raised when a character pack exceeds file count or uncompressed byte limits."""


class CharacterExportCheckFailedError(CharacterExportError):
    """Raised when pre-export package checks find blocking errors."""

    def __init__(self, report: Any) -> None:
        super().__init__(report.summary)
        self.report = report


@dataclass(frozen=True)
class ExportedArchive:
    """Exported temporary ZIP file handle and safe download filename metadata."""

    fileobj: IO[bytes]
    size_bytes: int
    download_filename: str
    ascii_filename: str


def _should_skip_dir(name: str) -> bool:
    lower = name.lower()
    return lower in _IGNORED_DIR_NAMES or name.startswith(".")


def _should_skip_file(name: str) -> bool:
    lower = name.lower()
    if lower in _IGNORED_FILE_NAMES:
        return True
    if name.startswith("."):
        return True
    if any(lower.endswith(suffix) for suffix in _IGNORED_FILE_SUFFIXES):
        return True
    return False


def _validate_pack_root(pack_folder: Path, characters_dir: Path) -> Path:
    """Ensures ``pack_folder`` is a real directory strictly under ``characters_dir``."""
    chars_root = Path(characters_dir).resolve()
    raw_folder = Path(pack_folder)

    # Reject if the pack folder itself or any intermediate segment under chars_root is a symlink.
    if raw_folder.is_symlink():
        raise CharacterExportUnsafePackError("角色包目录不能是符号链接")

    try:
        resolved_pack = raw_folder.resolve()
    except OSError as exc:
        raise CharacterExportUnsafePackError(f"无法解析角色包目录路径：{exc}") from exc

    if not resolved_pack.is_relative_to(chars_root) or resolved_pack == chars_root:
        raise CharacterExportUnsafePackError("角色包目录超出角色根目录边界")

    # Walk ancestor segments from raw_folder up to chars_root to reject intermediate symlinks.
    cursor = raw_folder
    while True:
        if cursor.is_symlink():
            raise CharacterExportUnsafePackError("角色包路径包含符号链接")
        try:
            if cursor.resolve() == chars_root:
                break
        except OSError as exc:
            raise CharacterExportUnsafePackError(f"无法校验角色包路径：{exc}") from exc
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent

    if not resolved_pack.is_dir():
        raise CharacterExportUnsafePackError("角色包目录不存在或不是有效目录")
    return resolved_pack


def _load_validated_behavior_bytes(pack_root: Path) -> bytes | None:
    """Returns canonical UTF-8 JSON bytes for ``behavior.json`` if present, or None."""
    cfg, behavior_path, behavior_err = validate_behavior_file(pack_root)
    if behavior_err is not None:
        if behavior_path is not None and (
            behavior_path.is_symlink() or "符号链接" in behavior_err or "超出" in behavior_err
        ):
            raise CharacterExportUnsafePackError(behavior_err)
        # Invalid/corrupt non-symlink behavior.json is omitted rather than poisoning the export.
        logger.warning("Skipping invalid behavior.json during export of %s: %s", pack_root, behavior_err)
        return None
    if cfg is None:
        return None
    payload = json.dumps(cfg.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    return payload.encode("utf-8")


_WEIGHT_FILE_SUFFIXES = frozenset({".ckpt", ".pth"})


def _is_weight_file_name(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(suffix) for suffix in _WEIGHT_FILE_SUFFIXES)


def _resolve_manifest_weight_files(existing_manifest: dict[str, Any], pack_root: Path) -> set[Path]:
    """Resolves in-pack regular files referenced by gpt_weights/sovits_weights (including pointer files)."""
    excluded: set[Path] = set()
    for field_key in ("gpt_weights", "sovits_weights"):
        rel = _normalize_relative_asset_ref(existing_manifest.get(field_key), pack_root)
        if rel is None:
            continue
        direct = pack_root / rel
        found = direct if (direct.is_file() and not direct.is_symlink()) else None
        if found is None:
            matched, _amb = _match_path_ignoring_case(pack_root, rel)
            if matched is not None and matched.is_file() and not matched.is_symlink():
                found = matched
        if found is not None:
            try:
                resolved = found.resolve()
                if resolved.is_relative_to(pack_root):
                    excluded.add(resolved)
            except OSError:
                continue
    return excluded


def _collect_export_assets(
    pack_root: Path,
    existing_manifest: dict[str, Any],
    profile: Any,
    *,
    include_weights: bool,
) -> list[tuple[str, Path, int]]:
    """Everything an export ships besides manifest.json and behavior.json.

    A full export also carries the weights the character speaks with when they are kept outside
    the pack, in place of the ones the manifest named before.
    """
    if not include_weights:
        return _collect_pack_assets(
            pack_root,
            include_weights=False,
            excluded_files=_resolve_manifest_weight_files(existing_manifest, pack_root),
        )
    bundled = [
        item for item in (resolve_pack_weight(key, existing_manifest, profile, pack_root) for key, _attr in WEIGHT_FIELDS)
        if item.status == "bundled"
    ]
    replaced: set[Path] = set()
    for item in bundled:
        replaced |= _resolve_manifest_weight_files({item.field_key: existing_manifest.get(item.field_key)}, pack_root)
    assets = [asset for asset in _collect_pack_assets(pack_root) if asset[1] not in replaced]
    for item in bundled:
        assert item.manifest_ref is not None and item.resolved_file is not None
        assets.append((item.manifest_ref, item.resolved_file, item.resolved_file.stat().st_size))
    return sorted(assets, key=lambda asset: asset[0])


def _collect_pack_assets(
    pack_root: Path,
    *,
    include_weights: bool = True,
    excluded_files: set[Path] | None = None,
) -> list[tuple[str, Path, int]]:
    """Collects ``(posix_arcname, resolved_path, size_bytes)`` under ``pack_root`` safely.

    Strictly rejects any symlink or path escaping ``pack_root`` anywhere in the tree.
    Skips OS/build junk, hidden dot-directories/files, sensitive DB/secret files,
    and root ``manifest.json`` / ``behavior.json`` (which are emitted normalized).
    When ``include_weights`` is False, also skips ``.ckpt`` / ``.pth`` files and any
    resolved file in ``excluded_files``.
    """
    collected: list[tuple[str, Path, int]] = []

    def _walk(current_dir: Path) -> None:
        try:
            entries = sorted(os.scandir(current_dir), key=lambda e: e.name)
        except OSError as exc:
            raise CharacterExportUnsafePackError(f"无法读取角色包目录：{exc}") from exc

        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_symlink():
                rel_label = entry_path.relative_to(pack_root).as_posix()
                raise CharacterExportUnsafePackError(f"角色包包含不允许的符号链接：{rel_label}")

            try:
                resolved = entry_path.resolve()
            except OSError as exc:
                raise CharacterExportUnsafePackError(f"无法解析文件路径：{exc}") from exc

            if not resolved.is_relative_to(pack_root):
                raise CharacterExportUnsafePackError("角色包内存在越界文件路径")

            if entry.is_dir(follow_symlinks=False):
                if _should_skip_dir(entry.name):
                    continue
                _walk(resolved)
                continue

            if not entry.is_file(follow_symlinks=False):
                continue

            rel_path = resolved.relative_to(pack_root)
            if len(rel_path.parts) == 1 and rel_path.name.lower() in {"manifest.json", BEHAVIOR_FILENAME}:
                continue
            if _should_skip_file(entry.name):
                continue
            if not include_weights and (_is_weight_file_name(entry.name) or (excluded_files and resolved in excluded_files)):
                continue

            try:
                size_bytes = entry.stat(follow_symlinks=False).st_size
            except OSError as exc:
                raise CharacterExportUnsafePackError(f"无法读取文件大小：{exc}") from exc

            collected.append((rel_path.as_posix(), resolved, size_bytes))

    _walk(pack_root)
    collected.sort(key=lambda item: item[0])
    return collected


def _make_zip_info(arcname: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=arcname, date_time=_DETERMINISTIC_ZIP_DATE)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


def _build_export_zip_sync(
    profile: Any,
    pack_folder: Path | None,
    characters_dir: Path,
    *,
    include_assets: bool,
    include_weights: bool = True,
    max_files: int = MAX_EXPORT_FILES,
    max_bytes: int = MAX_EXPORT_UNCOMPRESSED_BYTES,
) -> ExportedArchive:
    """Builds the character pack ZIP archive synchronously in a temporary file."""
    pack_root: Path | None = None
    if pack_folder is not None:
        pack_root = _validate_pack_root(pack_folder, characters_dir)

    existing_manifest = _load_existing_manifest(pack_root) if pack_root is not None else {}
    manifest_dict = _build_normalized_manifest(
        profile,
        existing_manifest,
        pack_root,
        include_assets=include_assets,
        include_weights=include_weights,
    )
    manifest_bytes = (json.dumps(manifest_dict, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    behavior_bytes = _load_validated_behavior_bytes(pack_root) if pack_root is not None else None

    asset_entries: list[tuple[str, Path, int]] = []
    if include_assets and pack_root is not None:
        asset_entries = _collect_export_assets(
            pack_root, existing_manifest, profile, include_weights=include_weights
        )

    # Combine virtual entries and disk assets in deterministic sorted POSIX order.
    virtual_entries: list[tuple[str, bytes]] = [("manifest.json", manifest_bytes)]
    if behavior_bytes is not None:
        virtual_entries.append((BEHAVIOR_FILENAME, behavior_bytes))

    total_files = len(virtual_entries) + len(asset_entries)
    if total_files > max_files:
        raise CharacterExportTooLargeError(
            f"角色包文件数量超过导出上限（{total_files} > {max_files}）"
        )

    total_uncompressed = sum(len(data) for _, data in virtual_entries) + sum(
        size for _, _, size in asset_entries
    )
    if total_uncompressed > max_bytes:
        raise CharacterExportTooLargeError(
            f"角色包总大小超过导出上限（{total_uncompressed} 字节 > {max_bytes} 字节）"
        )

    # Disk assets keep their known size: ``ZipFile.open(mode="w")`` decides up front
    # whether an entry needs ZIP64 from ``ZipInfo.file_size``, so a single asset over
    # 2 GiB written with ``file_size == 0`` fails with "File size too large".
    combined: list[tuple[str, bytes | tuple[Path, int]]] = [
        *[(name, data) for name, data in virtual_entries],
        *[(arcname, (path, size)) for arcname, path, size in asset_entries],
    ]
    combined.sort(key=lambda item: item[0])

    tmp_file = tempfile.TemporaryFile(prefix="g2v-char-export-", suffix=".zip")
    written_uncompressed = 0
    try:
        with zipfile.ZipFile(tmp_file, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname, payload in combined:
                zinfo = _make_zip_info(arcname)
                if isinstance(payload, bytes):
                    written_uncompressed += len(payload)
                    if written_uncompressed > max_bytes:
                        raise CharacterExportTooLargeError("角色包总大小超过导出上限")
                    zf.writestr(zinfo, payload)
                else:
                    path, size = payload
                    zinfo.file_size = size
                    with path.open("rb") as src, zf.open(zinfo, mode="w") as dst:
                        while True:
                            chunk = src.read(EXPORT_READ_CHUNK_BYTES)
                            if not chunk:
                                break
                            written_uncompressed += len(chunk)
                            if written_uncompressed > max_bytes:
                                raise CharacterExportTooLargeError("角色包总大小超过导出上限")
                            dst.write(chunk)

        tmp_file.flush()
        tmp_file.seek(0, os.SEEK_END)
        archive_size = tmp_file.tell()
        tmp_file.seek(0)
    except BaseException:
        tmp_file.close()
        raise

    utf8_name, ascii_name = build_download_filenames(
        manifest_dict["name"],
        profile.id,
        manifest_id=manifest_dict.get("id"),
    )
    return ExportedArchive(
        fileobj=tmp_file,
        size_bytes=archive_size,
        download_filename=utf8_name,
        ascii_filename=ascii_name,
    )


def _resolve_character_pack_folder(
    character_name: str,
    character_manager: CharacterManager,
    package_id: str | None = None,
) -> Path | None:
    """Locates the character's package folder via ``CharacterManager`` if present."""
    pkg = character_manager.get_character(character_name)
    if pkg is None and package_id:
        pkg = character_manager.get_character(package_id)
    if pkg is None:
        return None
    folder = getattr(pkg, "folder", None)
    return Path(folder) if folder is not None else None


async def export_character_package(
    character_id: int,
    *,
    include_assets: bool = True,
    include_weights: bool = True,
    character_manager: CharacterManager | None = None,
    max_files: int = MAX_EXPORT_FILES,
    max_bytes: int = MAX_EXPORT_UNCOMPRESSED_BYTES,
) -> ExportedArchive:
    """Exports a character's portable ``.zip`` package archive.

    Raises:
        CharacterExportNotFoundError: when ``character_id`` does not exist.
        CharacterExportUnsafePackError: when the pack contains symlinks or escapes root.
        CharacterExportTooLargeError: when file count or uncompressed size exceeds caps.
        CharacterExportCheckFailedError: when pre-export checks find blocking errors.
    """
    from galgame2voice.services.character_package_check import check_character_package_sync

    if character_id < 1:
        raise CharacterExportNotFoundError(f"Character with ID {character_id} not found")

    async with get_db() as conn:
        profile = await crud.get_voice_profile(conn, character_id)
        if profile is None:
            raise CharacterExportNotFoundError(f"Character with ID {character_id} not found")
        if is_builtin_profile(profile):
            raise CharacterExportUnsafePackError(f"内置角色「{profile.name}」不支持导出为角色包。")
        is_lookalike = await _is_lookalike_voice(conn, profile.name, profile)

    mgr = character_manager if character_manager is not None else get_character_manager()
    pack_folder = (
        None
        if is_lookalike
        else await asyncio.to_thread(
            _resolve_character_pack_folder,
            profile.name,
            mgr,
            getattr(profile, "package_id", None),
        )
    )

    report = await asyncio.to_thread(
        check_character_package_sync,
        character_id,
        profile,
        pack_folder,
        mgr.characters_dir,
        include_assets=include_assets,
        include_weights=include_weights,
        max_files=max_files,
        max_bytes=max_bytes,
    )
    if not report.ok:
        error_codes = {item.code for item in report.issues if item.severity == "error"}
        if error_codes <= {"pack_symlink", "pack_path_escape"}:
            raise CharacterExportUnsafePackError(report.summary)
        if error_codes <= {"export_too_many_files", "export_too_large"}:
            raise CharacterExportTooLargeError(report.summary)
        raise CharacterExportCheckFailedError(report)

    return await asyncio.to_thread(
        _build_export_zip_sync,
        profile,
        pack_folder,
        mgr.characters_dir,
        include_assets=include_assets,
        include_weights=include_weights,
        max_files=max_files,
        max_bytes=max_bytes,
    )


__all__ = [
    "CharacterExportCheckFailedError",
    "CharacterExportError",
    "CharacterExportNotFoundError",
    "CharacterExportTooLargeError",
    "CharacterExportUnsafePackError",
    "EXPORT_READ_CHUNK_BYTES",
    "ExportedArchive",
    "MAX_EXPORT_FILES",
    "MAX_EXPORT_UNCOMPRESSED_BYTES",
    "build_content_disposition",
    "build_download_filenames",
    "export_character_package",
]
