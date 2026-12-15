"""Portable character package (.zip) exporter for /api/characters/{character_id}/export."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import IO, Any
from urllib.parse import quote
import zipfile

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_manifest import (
    CHARACTER_IDENTITY_MAX_LENGTH,
    clean_character_work,
    read_manifest_text,
)
from galgame2voice.services.character_behavior import (
    BEHAVIOR_FILENAME,
    validate_behavior_file,
)
from galgame2voice.services.character_manager import CharacterManager, get_character_manager
from galgame2voice.services.chat_pipelines.context_builder import _is_lookalike_voice
from galgame2voice.text_encoding import decode_text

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

_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_ASCII_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


class CharacterExportError(Exception):
    """Base domain error for character package export failures."""


class CharacterExportNotFoundError(CharacterExportError):
    """Raised when the requested character does not exist."""


class CharacterExportUnsafePackError(CharacterExportError):
    """Raised when a character pack contains symlinks or escapes the characters root."""


class CharacterExportTooLargeError(CharacterExportError):
    """Raised when a character pack exceeds file count or uncompressed byte limits."""


@dataclass(frozen=True)
class ExportedArchive:
    """Exported temporary ZIP file handle and safe download filename metadata."""

    fileobj: IO[bytes]
    size_bytes: int
    download_filename: str
    ascii_filename: str


def _sanitize_utf8_stem(raw_name: str, fallback: str) -> str:
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", (raw_name or "").strip()).strip(". ")
    cleaned = cleaned[:80].rstrip(". ")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def _sanitize_ascii_stem(raw_name: str, fallback: str) -> str:
    cleaned = _ASCII_SAFE_RE.sub("_", (raw_name or "").strip()).strip("._-")
    cleaned = cleaned[:80].rstrip("._-")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def build_download_filenames(
    character_name: str,
    character_id: int,
    *,
    manifest_id: str | None = None,
) -> tuple[str, str]:
    """Returns ``(utf8_filename, ascii_fallback_filename)`` ending in ``.zip``."""
    fallback = f"character-{character_id}"
    utf8_stem = _sanitize_utf8_stem(character_name, fallback)
    ascii_stem = _sanitize_ascii_stem(character_name, "")
    if not ascii_stem and manifest_id:
        ascii_stem = _sanitize_ascii_stem(manifest_id, "")
    if not ascii_stem:
        ascii_stem = fallback
    return f"{utf8_stem}.zip", f"{ascii_stem}.zip"


def build_content_disposition(utf8_filename: str, ascii_filename: str) -> str:
    """Builds an RFC 6266 Content-Disposition header with ASCII fallback and UTF-8 filename*."""
    safe_ascii = _ASCII_SAFE_RE.sub("_", ascii_filename).strip("._-") or "character.zip"
    if not safe_ascii.lower().endswith(".zip"):
        safe_ascii = f"{safe_ascii}.zip"
    encoded_utf8 = quote(utf8_filename, safe="")
    return f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_utf8}'


def _is_windows_drive_path(value: str) -> bool:
    return len(value) >= 2 and value[1] == ":" and value[0].isalpha()


def _normalize_relative_asset_ref(value: object, pack_root: Path | None) -> str | None:
    """Normalizes a relative manifest path to POSIX slashes; strips host-absolute leaks."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or _is_windows_drive_path(posix):
        if pack_root is not None:
            try:
                resolved = Path(raw).resolve()
                if resolved.is_relative_to(pack_root):
                    return resolved.relative_to(pack_root).as_posix()
            except OSError:
                return None
        return None
    parts = [part for part in posix.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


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


def _load_existing_manifest(pack_root: Path) -> dict[str, Any]:
    """Reads and parses root ``manifest.json`` (case-insensitive) from ``pack_root`` if present and safe."""
    manifest_path: Path | None = None
    exact = pack_root / "manifest.json"
    if exact.exists() or exact.is_symlink():
        manifest_path = exact
    else:
        for entry in sorted(pack_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.lower() == "manifest.json":
                manifest_path = entry
                break
    if manifest_path is None:
        return {}
    if manifest_path.is_symlink():
        raise CharacterExportUnsafePackError("manifest.json 不能是符号链接")
    try:
        resolved = manifest_path.resolve()
    except OSError as exc:
        raise CharacterExportUnsafePackError(f"无法解析 manifest.json 路径：{exc}") from exc
    if not resolved.is_relative_to(pack_root) or not resolved.is_file():
        raise CharacterExportUnsafePackError("manifest.json 路径超出角色包目录边界")

    try:
        raw_text = read_manifest_text(resolved)
        raw_data = json.loads(raw_text)
    except Exception as exc:
        logger.warning("Failed to parse existing manifest.json at %s: %s", resolved, exc)
        return {}
    return dict(raw_data) if isinstance(raw_data, dict) else {}


def _load_system_prompt_fallback(pack_root: Path) -> str:
    prompt_path = pack_root / "system_prompt.txt"
    if prompt_path.is_symlink():
        raise CharacterExportUnsafePackError("system_prompt.txt 不能是符号链接")
    if not prompt_path.is_file():
        return ""
    try:
        resolved = prompt_path.resolve()
        if not resolved.is_relative_to(pack_root):
            raise CharacterExportUnsafePackError("system_prompt.txt 路径超出角色包目录边界")
        return decode_text(resolved.read_bytes()).strip()
    except CharacterExportUnsafePackError:
        raise
    except Exception:
        return ""


def _build_normalized_manifest(
    profile: Any,
    existing: dict[str, Any],
    pack_root: Path | None,
    *,
    include_assets: bool = True,
) -> dict[str, Any]:
    """Merges on-disk pack manifest with DB profile metadata into a clean re-importable manifest."""
    manifest: dict[str, Any] = dict(existing)

    raw_id = manifest.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        fallback_id = _sanitize_ascii_stem(getattr(profile, "name", ""), "") or f"character_{profile.id}"
        manifest["id"] = fallback_id[:CHARACTER_IDENTITY_MAX_LENGTH]
    else:
        manifest["id"] = raw_id.strip()[:CHARACTER_IDENTITY_MAX_LENGTH]

    prof_name = (getattr(profile, "name", "") or "").strip()
    if prof_name:
        manifest["name"] = prof_name[:CHARACTER_IDENTITY_MAX_LENGTH]
    elif not isinstance(manifest.get("name"), str) or not manifest["name"].strip():
        manifest["name"] = manifest["id"]

    manifest.setdefault("manifest_version", "2.0")
    manifest.setdefault("version", "1.0.0")

    prof_desc = getattr(profile, "description", None)
    if isinstance(prof_desc, str) and prof_desc.strip():
        manifest["description"] = prof_desc
    else:
        manifest.setdefault("description", "")

    prof_prompt = getattr(profile, "system_prompt", None)
    if isinstance(prof_prompt, str) and prof_prompt.strip():
        manifest["system_prompt"] = prof_prompt
    elif not isinstance(manifest.get("system_prompt"), str) or not manifest["system_prompt"].strip():
        fallback_prompt = _load_system_prompt_fallback(pack_root) if pack_root is not None else ""
        manifest["system_prompt"] = fallback_prompt

    for weight_key in ("gpt_weights", "sovits_weights"):
        if not include_assets:
            manifest.pop(weight_key, None)
        elif weight_key in manifest and manifest[weight_key] is not None:
            normalized = _normalize_relative_asset_ref(manifest[weight_key], pack_root)
            if normalized is not None:
                manifest[weight_key] = normalized
            else:
                manifest.pop(weight_key, None)

    if not include_assets:
        manifest.pop("portrait", None)
    elif isinstance(manifest.get("portrait"), str):
        norm_portrait = _normalize_relative_asset_ref(manifest["portrait"], pack_root)
        if norm_portrait is not None:
            manifest["portrait"] = norm_portrait
        else:
            manifest.pop("portrait", None)
    elif isinstance(manifest.get("portrait"), dict):
        cleaned_portrait: dict[str, Any] = {}
        for pk, pv in manifest["portrait"].items():
            if isinstance(pv, str) and (Path(pv).is_absolute() or "/" in pv or "\\" in pv):
                norm_pv = _normalize_relative_asset_ref(pv, pack_root)
                if norm_pv is not None:
                    cleaned_portrait[pk] = norm_pv
            else:
                cleaned_portrait[pk] = pv
        manifest["portrait"] = cleaned_portrait

    raw_emotions = manifest.get("emotions")
    normalized_emotions: dict[str, Any] = {}
    if isinstance(raw_emotions, dict):
        for emo_key, emo_val in raw_emotions.items():
            if not isinstance(emo_key, str) or not isinstance(emo_val, dict):
                continue
            emo_copy = dict(emo_val)
            if not include_assets:
                emo_copy.pop("audio", None)
            else:
                audio_ref = _normalize_relative_asset_ref(emo_copy.get("audio"), pack_root)
                if audio_ref is not None:
                    emo_copy["audio"] = audio_ref
                else:
                    emo_copy.pop("audio", None)
            normalized_emotions[emo_key] = emo_copy
    manifest["emotions"] = normalized_emotions

    if not manifest.get("default_emotion"):
        manifest["default_emotion"] = next(iter(normalized_emotions), "gentle")

    if "work" in manifest:
        cleaned_work = clean_character_work(manifest.get("work"))
        if cleaned_work is not None:
            manifest["work"] = cleaned_work
        else:
            manifest.pop("work", None)

    # Strip any accidental sensitive keys that should never be exported in a portable pack.
    for forbidden_key in ("api_key", "api_keys", "secret", "secrets", "console_token", "memories", "history"):
        manifest.pop(forbidden_key, None)

    return manifest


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


def _collect_pack_assets(pack_root: Path) -> list[tuple[str, Path, int]]:
    """Collects ``(posix_arcname, resolved_path, size_bytes)`` under ``pack_root`` safely.

    Strictly rejects any symlink or path escaping ``pack_root`` anywhere in the tree.
    Skips OS/build junk, hidden dot-directories/files, sensitive DB/secret files,
    and root ``manifest.json`` / ``behavior.json`` (which are emitted normalized).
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
    max_files: int = MAX_EXPORT_FILES,
    max_bytes: int = MAX_EXPORT_UNCOMPRESSED_BYTES,
) -> ExportedArchive:
    """Builds the character pack ZIP archive synchronously in a temporary file."""
    pack_root: Path | None = None
    if pack_folder is not None:
        pack_root = _validate_pack_root(pack_folder, characters_dir)

    existing_manifest = _load_existing_manifest(pack_root) if pack_root is not None else {}
    manifest_dict = _build_normalized_manifest(
        profile, existing_manifest, pack_root, include_assets=include_assets
    )
    manifest_bytes = (json.dumps(manifest_dict, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    behavior_bytes = _load_validated_behavior_bytes(pack_root) if pack_root is not None else None

    asset_entries: list[tuple[str, Path, int]] = []
    if include_assets and pack_root is not None:
        asset_entries = _collect_pack_assets(pack_root)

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

    combined: list[tuple[str, bytes | Path]] = [
        *[(name, data) for name, data in virtual_entries],
        *[(arcname, path) for arcname, path, _size in asset_entries],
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
                    with payload.open("rb") as src, zf.open(zinfo, mode="w") as dst:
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
) -> Path | None:
    """Locates the character's package folder via ``CharacterManager`` if present."""
    pkg = character_manager.get_character(character_name)
    if pkg is None:
        return None
    folder = getattr(pkg, "folder", None)
    return Path(folder) if folder is not None else None


async def export_character_package(
    character_id: int,
    *,
    include_assets: bool = True,
    character_manager: CharacterManager | None = None,
    max_files: int = MAX_EXPORT_FILES,
    max_bytes: int = MAX_EXPORT_UNCOMPRESSED_BYTES,
) -> ExportedArchive:
    """Exports a character's portable ``.zip`` package archive.

    Raises:
        CharacterExportNotFoundError: when ``character_id`` does not exist.
        CharacterExportUnsafePackError: when the pack contains symlinks or escapes root.
        CharacterExportTooLargeError: when file count or uncompressed size exceeds caps.
    """
    if character_id < 1:
        raise CharacterExportNotFoundError(f"Character with ID {character_id} not found")

    async with get_db() as conn:
        profile = await crud.get_voice_profile(conn, character_id)
        if profile is None:
            raise CharacterExportNotFoundError(f"Character with ID {character_id} not found")
        is_lookalike = await _is_lookalike_voice(conn, profile.name, profile)

    mgr = character_manager if character_manager is not None else get_character_manager()
    pack_folder = None if is_lookalike else await asyncio.to_thread(_resolve_character_pack_folder, profile.name, mgr)

    return await asyncio.to_thread(
        _build_export_zip_sync,
        profile,
        pack_folder,
        mgr.characters_dir,
        include_assets=include_assets,
        max_files=max_files,
        max_bytes=max_bytes,
    )


__all__ = [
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
