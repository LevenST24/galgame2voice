"""Streaming character package archive (.zip / .tar) importer for /api/characters/import."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil as shutil
import sys
import tempfile
import time as time
import types
from typing import Any

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse

from galgame2voice.config import get_settings
from galgame2voice.database.crud_modules.voice_profiles import update_voice_profile
from galgame2voice.database.models import VoiceProfileUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services import character_archive_extract as _archive_extract
from galgame2voice.services import character_package_staging as _package_staging
from galgame2voice.services.character_archive_extract import (
    EXTRACT_COPY_CHUNK_BYTES as EXTRACT_COPY_CHUNK_BYTES,
    LONG_PATH_DETAIL as LONG_PATH_DETAIL,
    MAX_IMPORT_BYTES as MAX_IMPORT_BYTES,
    MAX_IMPORT_MEMBERS as MAX_IMPORT_MEMBERS,
    MEMBER_LIMIT_EXCEEDED_DETAIL as MEMBER_LIMIT_EXCEEDED_DETAIL,
    SIZE_LIMIT_EXCEEDED_DETAIL as SIZE_LIMIT_EXCEEDED_DETAIL,
    STALE_IMPORT_TEMP_SECONDS as STALE_IMPORT_TEMP_SECONDS,
    TEMP_FILE_DELETE_WAIT_SECONDS as TEMP_FILE_DELETE_WAIT_SECONDS,
    _ILLEGAL_FOLDER_CHARS_RE as _ILLEGAL_FOLDER_CHARS_RE,
    _LEGACY_ZIP_ENCODINGS as _LEGACY_ZIP_ENCODINGS,
    _MAX_MANIFEST_PROBE_BYTES as _MAX_MANIFEST_PROBE_BYTES,
    _MAX_MANIFEST_PROBE_COUNT as _MAX_MANIFEST_PROBE_COUNT,
    _OS_METADATA_NAMES as _OS_METADATA_NAMES,
    _WINDOWS_RESERVED_NAMES as _WINDOWS_RESERVED_NAMES,
    _ImportValidationError as _ImportValidationError,
    _add_portrait_sprite_paths as _add_portrait_sprite_paths,
    _choose_zip_name_encoding as _choose_zip_name_encoding,
    _decode_zip_member_name as _decode_zip_member_name,
    _extract_members as _extract_members,
    _is_long_path_error as _is_long_path_error,
    _is_os_metadata as _is_os_metadata,
    _manifest_strings as _manifest_strings,
    _plausible_gbk as _plausible_gbk,
    _raw_zip_member_name as _raw_zip_member_name,
    _reference_score as _reference_score,
    _resolve_safe_extract_path as _resolve_safe_extract_path,
    _rmtree_force as _rmtree_force,
    _zip_name_references as _zip_name_references,
    detect_archive_format as detect_archive_format,
    discard_temp_file as discard_temp_file,
    extract_archive_safely as extract_archive_safely,
    sweep_import_leftovers as sweep_import_leftovers,
)
from galgame2voice.services.character_behavior import (
    BEHAVIOR_FILENAME,
    clear_behavior_config_cache,
    validate_behavior_file,
)
from galgame2voice.services.character_identity import DuplicateCharacterId, OWN_VOICE_SUFFIX
from galgame2voice.services.character_manager import (
    CharacterManager,
    CharacterPackage,
    get_character_manager,
)
from galgame2voice.services.character_package_salvage import drop_unusable_emotions
from galgame2voice.services.character_package_staging import (
    _OWN_VOICE_COLS as _OWN_VOICE_COLS,
    _VOICE_FILE_COLUMNS as _VOICE_FILE_COLUMNS,
    _backup_installed_folder as _backup_installed_folder,
    _claim_own_voices as _claim_own_voices,
    _clear_for_restore as _clear_for_restore,
    _display_name_occupants as _display_name_occupants,
    _files_other_voices_use as _files_other_voices_use,
    _keep_left_out_files as _keep_left_out_files,
    _manifest_display_name as _manifest_display_name,
    _manifest_id_key as _manifest_id_key,
    _missing_character_audio as _missing_character_audio,
    _own_voice_clashes as _own_voice_clashes,
    _own_voice_weights_in_folders as _own_voice_weights_in_folders,
    _place_packages as _place_packages,
    _profile_missing_voice_weights as _profile_missing_voice_weights,
    _rename_own_voices as _rename_own_voices,
    _restore_own_voices as _restore_own_voices,
    _retire_other_folders as _retire_other_folders,
    _rollback_and_rescan as _rollback_and_rescan,
    _safe_relative_package_path as _safe_relative_package_path,
    _staged_identities as _staged_identities,
    _target_installed_folders as _target_installed_folders,
    _validate_placed_packages as _validate_placed_packages,
)
from galgame2voice.services.character_voice_catalog import (
    _move_folder as _move_folder,
    _resolved_path,
    get_character_voice_catalog,
)
from galgame2voice.utils.async_tasks import await_protected
from galgame2voice.utils.logger import sanitize_error_detail

STREAM_WRITE_BUFFER_BYTES = 1024 * 1024  # 1 MiB
MAX_PACKAGE_DISCOVERY_DEPTH = 3

NO_PACKAGE_FOUND_DETAIL = "没有找到角色包：需要包含 manifest.json 的文件夹"

logger = logging.getLogger("galgame2voice.services.character_package_import")


def _package_missing_voice_weights(pkg: CharacterPackage) -> bool:
    """True when GPT or SoVITS does not resolve to a file the catalog accepts."""
    missing = CharacterManager._weight_needs_healing
    return missing(pkg.resolve_weight_path("gpt_weights")) or missing(pkg.resolve_weight_path("sovits_weights"))


def _package_import_meta(pkg: CharacterPackage, profile: Any = None) -> tuple[bool, bool]:
    """Returns (missing_voice_weights, has_behavior) for an imported character package."""
    missing_weights = _package_missing_voice_weights(pkg)
    if missing_weights and profile is not None:
        missing_weights = _profile_missing_voice_weights(pkg, profile)
    return (
        missing_weights,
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


def _missing_package_detail(filename: str, extract_dir: Path) -> str:
    inner = next((p for p in sorted(extract_dir.rglob("*")) if p.suffix.lower() in (".zip", ".7z", ".rar") and p.is_file()), None)
    if inner is not None:
        return f"里面还套着一个压缩包「{inner.name}」。请先把外层解压，再导入里面的「{inner.name}」。"
    name = filename.strip().lower()
    if name.endswith((".zip", ".tar", ".tgz", ".tar.gz")):
        return "这个压缩包里没有角色包（找不到 manifest.json）。请确认下载的是角色包，不是单独的语音模型或立绘。"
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
        raise HTTPException(422, _missing_package_detail(filename, extract_dir))
    seen: set[str] = set()
    for folder_name, _ in found:
        if folder_name in seen:
            raise HTTPException(422, f"导入内容中包含多个同名角色包文件夹「{folder_name}」，请重命名后重试。")
        seen.add(folder_name)
    return found


async def _stream_request_to_file(request: Request, archive_path: Path, max_bytes: int = MAX_IMPORT_BYTES) -> None:
    raw_cl = (request.headers.get("content-length") or "").strip()
    if raw_cl.isdigit() and int(raw_cl) > max_bytes:
        raise HTTPException(413, SIZE_LIMIT_EXCEEDED_DETAIL)
    total, buf = 0, bytearray()
    fh = await asyncio.to_thread(archive_path.open, "wb")
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, SIZE_LIMIT_EXCEEDED_DETAIL)
            buf.extend(chunk)
            if len(buf) >= STREAM_WRITE_BUFFER_BYTES:
                await asyncio.to_thread(fh.write, bytes(buf))
                buf.clear()
        if buf:
            await asyncio.to_thread(fh.write, bytes(buf))
    finally:
        await asyncio.to_thread(fh.close)
    if total == 0:
        raise HTTPException(400, "这个文件是空的，多半是没下载完，请重新下载后再导入。")


async def import_character_archive_file(
    request: Request,
    archive_path: Path,
    *,
    filename: str = "",
    overwrite: bool = False,
    same_name: str = "",
    own_work: bool = False,
) -> dict[str, Any] | JSONResponse:
    """Safely unpacks, validates, and installs character package(s) from a local archive file.

    An emotion whose clip cannot be used is left out, since whoever received the package cannot repair it.
    With own_work (the creation wizard) it is refused instead, so the author can fix it right there.
    """
    settings = get_settings()
    temp_root = settings.data_dir / "character_import"
    await asyncio.to_thread(temp_root.mkdir, parents=True, exist_ok=True)
    staging_dir = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="imp-", dir=str(temp_root)))

    try:
        def _prepare() -> tuple[list[tuple[str, Path]], list[str], dict[Path, list[str]]]:
            fmt = detect_archive_format(archive_path)
            extract_archive_safely(archive_path, fmt, staging_dir / "extracted", max_bytes=MAX_IMPORT_BYTES)
            discard_temp_file(archive_path)
            discovered_pkgs = discover_extracted_packages(staging_dir / "extracted", filename=filename)
            behavior_warns = _sanitize_staged_behavior_files(discovered_pkgs)
            return discovered_pkgs, behavior_warns, {} if own_work else drop_unusable_emotions(discovered_pkgs)

        staged, behavior_warnings, skipped_by_source = await asyncio.to_thread(_prepare)
        lock = getattr(request.app.state, "character_rescan_lock", None)
        if lock is None:
            lock = request.app.state.character_rescan_lock = asyncio.Lock()

        char_mgr, catalog = get_character_manager(), get_character_voice_catalog()
        async with lock:
            chars_dir = char_mgr.characters_dir
            await asyncio.to_thread(chars_dir.mkdir, parents=True, exist_ok=True)
            staged = await asyncio.to_thread(_target_installed_folders, staged, chars_dir)
            # The package may land in the folder of the character it updates, under another name.
            skipped_emotions = {name: skipped_by_source.get(src, []) for name, src in staged}
            existing = [name for name, _ in staged if (chars_dir / name).exists()]
            occupants = await asyncio.to_thread(_display_name_occupants, staged, chars_dir)
            # 同文件夹的更新和换文件夹的同名角色都要先列出来，确认后才挪走。
            blocked = list(dict.fromkeys([*existing, *(folder for _display, folder in occupants)]))
            if blocked and not overwrite:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "code": "package_exists",
                        "names": blocked,
                        "display_names": await asyncio.to_thread(
                            lambda: [_manifest_display_name(chars_dir / name) or name for name in blocked]
                        ),
                        "detail": f"已有同名角色包：{'、'.join(blocked)}",
                    },
                )
            retired_names = {display for display, _folder in occupants}

            # A voice the user made under the same name would silently get the package's persona and files.
            clashes = await _own_voice_clashes(staged, char_mgr)
            if clashes and same_name not in ("replace", "keep_both"):
                names = [c["profile_name"] for c in clashes]
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "code": "own_voice_same_name",
                        "names": names,
                        "suffix": OWN_VOICE_SUFFIX,
                        "detail": f"你自己建的音色和角色包同名：{'、'.join(names)}",
                    },
                )

            placed: list[Path] = []
            backups: list[tuple[Path, Path]] = []
            snapshots: list[dict[str, Any]] = []
            carried: set[Path] = set()

            async def _undo() -> None:
                await _restore_own_voices(snapshots)
                await _rollback_and_rescan(placed, backups, catalog, char_mgr)

            try:
                if clashes and same_name in ("keep_both", "replace"):
                    snapshots.extend(c["snap"] for c in clashes)
                    if same_name == "keep_both":
                        await _rename_own_voices(clashes)
                    else:
                        await _claim_own_voices(clashes)
                backup_root = settings.data_dir / "replaced_characters"
                if occupants:
                    await asyncio.to_thread(
                        _retire_other_folders, [folder for _display, folder in occupants], chars_dir, backup_root, backups
                    )
                used_elsewhere = await _files_other_voices_use(existing, chars_dir, char_mgr)
                own_weights = await _own_voice_weights_in_folders(existing, chars_dir, char_mgr)
                await asyncio.to_thread(
                    _place_packages,
                    staged,
                    chars_dir,
                    backup_root,
                    placed,
                    backups,
                    used_elsewhere,
                    carried,
                    own_weights,
                )
            except BaseException as exc:
                await await_protected(_undo())
                if not isinstance(exc, Exception):
                    raise
                if isinstance(exc, PermissionError):
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        "角色包文件夹正被其他程序占用，没能替换，原来的角色包没有改动。"
                        "请关闭打开这个文件夹的窗口或程序（例如资源管理器、播放器、杀毒软件）后再试。",
                    ) from exc
                raise HTTPException(500, f"移动角色包失败：{sanitize_error_detail(exc)}") from exc

            imported_pkgs: list[CharacterPackage] = []
            try:
                rescan_res = await catalog.rescan_packages_unlocked(
                    character_manager=char_mgr,
                    db_factory=get_db,
                    validate_before_sync=lambda mgr, _: _validate_placed_packages(
                        mgr, placed, imported_pkgs, own_work=own_work
                    ),
                )
                imported_items: list[dict[str, Any]] = []
                async with get_db() as conn:
                    for pkg in imported_pkgs:
                        prof = await catalog.resolve_profile_by_name(conn, pkg.name, character_manager=char_mgr)
                        if prof is None:
                            raise _ImportValidationError(
                                f"角色包「{pkg.name}」未能同步为可用音色，请检查是否存在同名音色冲突。"
                            )
                        if same_name == "replace" and any(c["profile_id"] == prof.id for c in clashes):
                            d = await asyncio.to_thread(CharacterManager._resolve_package_profile_defaults, pkg)
                            prof = (
                                await update_voice_profile(
                                    conn,
                                    prof.id,
                                    VoiceProfileUpdate(
                                        name=pkg.name,
                                        description=pkg.manifest.description,
                                        gpt_weights_path=d["gpt_weights"],
                                        sovits_weights_path=d["sovits_weights"],
                                        ref_audio_path=d["ref_audio_str"],
                                        prompt_text=d["prompt_text"],
                                        prompt_lang=d["prompt_lang"],
                                        text_lang="ja",
                                        system_prompt=d["system_prompt"],
                                    ),
                                )
                                or prof
                            )
                        elif pkg.name in retired_names and _missing_character_audio(prof.ref_audio_path or ""):
                            # 旧文件夹已经备份走了，原来的参考音还指着那边。换成新包里的。
                            d = await asyncio.to_thread(CharacterManager._resolve_package_profile_defaults, pkg)
                            prof = (
                                await update_voice_profile(
                                    conn,
                                    prof.id,
                                    VoiceProfileUpdate(
                                        ref_audio_path=d["ref_audio_str"],
                                        prompt_text=d["prompt_text"],
                                        prompt_lang=d["prompt_lang"],
                                    ),
                                )
                                or prof
                            )
                        # Old files kept only for a custom voice must not hold the character on its old model.
                        stale = [
                            k
                            for k in _VOICE_FILE_COLUMNS
                            if (resolved := _resolved_path(getattr(prof, k, None))) in carried
                            and resolved.is_relative_to(pkg.folder)
                        ]
                        if stale:
                            d = await asyncio.to_thread(CharacterManager._resolve_package_profile_defaults, pkg)
                            fresh = {
                                "gpt_weights_path": d["gpt_weights"],
                                "sovits_weights_path": d["sovits_weights"],
                                "ref_audio_path": d["ref_audio_str"],
                                "prompt_text": d["prompt_text"],
                                "prompt_lang": d["prompt_lang"],
                            }
                            if "ref_audio_path" in stale:
                                stale += ["prompt_text", "prompt_lang"]
                            prof = (
                                await update_voice_profile(
                                    conn, prof.id, VoiceProfileUpdate(**{k: fresh[k] for k in stale})
                                )
                                or prof
                            )
                        missing_weights, has_behavior = await asyncio.to_thread(_package_import_meta, pkg, prof)
                        imported_items.append(
                            {
                                "name": pkg.name,
                                "folder": pkg.folder.name,
                                "character_id": pkg.id,
                                "profile_id": prof.id,
                                "missing_voice_weights": missing_weights,
                                "has_behavior": has_behavior,
                                "skipped_emotions": skipped_emotions.get(pkg.folder.name, []),
                            }
                        )
                    if same_name == "replace" and clashes:
                        taken_ids = {item["profile_id"] for item in imported_items}
                        unclaimed = [c for c in clashes if c["profile_id"] not in taken_ids]
                        for clash in unclaimed:
                            await conn.execute(
                                "UPDATE voice_profiles SET package_id = ? WHERE id = ?;",
                                (clash["snap"].get("package_id"), clash["profile_id"]),
                            )
                        if unclaimed:
                            await conn.commit()
            except (_ImportValidationError, DuplicateCharacterId, HTTPException) as exc:
                await await_protected(_undo())
                raise HTTPException(422, str(getattr(exc, "detail", exc))) from exc
            except BaseException:
                await await_protected(_undo())
                raise

            clear_behavior_config_cache()

            combined_warnings = [w for w in (rescan_res["catalog_warning"], *behavior_warnings) if w]
            return {
                "status": "ok",
                "imported": imported_items,
                "active_profile_id": rescan_res["active_profile_id"],
                "total_profiles": rescan_res["total_profiles"],
                "catalog_warning": "".join(combined_warnings) or None,
                "behavior_warnings": behavior_warnings,
                "kept_own_voices": [
                    {"name": c["profile_name"], "renamed_to": c["renamed_to"]} for c in clashes if "renamed_to" in c
                ],
            }
    finally:
        await asyncio.to_thread(_rmtree_force, staging_dir)


async def import_character_archive(
    request: Request, *, filename: str = "", overwrite: bool = False, same_name: str = ""
) -> dict[str, Any] | JSONResponse:
    """Streams, safely unpacks, validates, and installs character package(s)."""
    temp_root = get_settings().data_dir / "character_import"
    await asyncio.to_thread(temp_root.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(sweep_import_leftovers, temp_root.parent)
    fd, raw_upload = await asyncio.to_thread(tempfile.mkstemp, prefix="up-", suffix=".bin", dir=str(temp_root))
    os.close(fd)
    upload_path = Path(raw_upload)
    try:
        await _stream_request_to_file(request, upload_path, MAX_IMPORT_BYTES)
        return await import_character_archive_file(
            request, upload_path, filename=filename, overwrite=overwrite, same_name=same_name
        )
    finally:
        await asyncio.to_thread(discard_temp_file, upload_path)


_ARCHIVE_EXPORTS = frozenset(
    {
        "EXTRACT_COPY_CHUNK_BYTES", "LONG_PATH_DETAIL", "MAX_IMPORT_BYTES", "MAX_IMPORT_MEMBERS",
        "MEMBER_LIMIT_EXCEEDED_DETAIL", "SIZE_LIMIT_EXCEEDED_DETAIL", "STALE_IMPORT_TEMP_SECONDS",
        "TEMP_FILE_DELETE_WAIT_SECONDS", "_ILLEGAL_FOLDER_CHARS_RE", "_LEGACY_ZIP_ENCODINGS",
        "_MAX_MANIFEST_PROBE_BYTES", "_MAX_MANIFEST_PROBE_COUNT", "_OS_METADATA_NAMES",
        "_WINDOWS_RESERVED_NAMES", "_ImportValidationError", "_add_portrait_sprite_paths",
        "_choose_zip_name_encoding", "_decode_zip_member_name", "_extract_members", "_is_long_path_error",
        "_is_os_metadata", "_manifest_strings", "_plausible_gbk", "_raw_zip_member_name",
        "_reference_score", "_resolve_safe_extract_path", "_rmtree_force", "_zip_name_references",
        "detect_archive_format", "discard_temp_file", "extract_archive_safely", "sweep_import_leftovers",
    }
)
_STAGING_EXPORTS = frozenset(
    {
        "_OWN_VOICE_COLS", "_VOICE_FILE_COLUMNS", "_backup_installed_folder", "_claim_own_voices",
        "_clear_for_restore", "_display_name_occupants", "_files_other_voices_use", "_keep_left_out_files",
        "_manifest_display_name", "_manifest_id_key", "_missing_character_audio", "_own_voice_clashes",
        "_own_voice_weights_in_folders", "_place_packages", "_profile_missing_voice_weights",
        "_rename_own_voices", "_restore_own_voices", "_retire_other_folders",
        "_rollback_and_rescan", "_safe_relative_package_path", "_staged_identities",
        "_target_installed_folders", "_validate_placed_packages",
    }
)
_SHARED_SYNC_TARGETS: dict[str, tuple[types.ModuleType, ...]] = {
    "_ImportValidationError": (_archive_extract, _package_staging),
    "_rmtree_force": (_archive_extract, _package_staging),
    "shutil": (_archive_extract, _package_staging),
    "time": (_archive_extract, _package_staging),
    "get_db": (_package_staging,),
    "get_settings": (_package_staging,),
    "_move_folder": (_package_staging,),
    "_resolved_path": (_package_staging,),
    "update_voice_profile": (_package_staging,),
    "clear_behavior_config_cache": (_package_staging,),
}


class _CharacterPackageImportModule(types.ModuleType):
    """Keep legacy character_package_import monkeypatch attributes synchronized with extracted submodules."""

    def __getattribute__(self, name: str) -> Any:
        if name in _ARCHIVE_EXPORTS:
            return getattr(_archive_extract, name)
        if name in _STAGING_EXPORTS:
            return getattr(_package_staging, name)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        targets = _SHARED_SYNC_TARGETS.get(name)
        if targets is not None:
            for mod in targets:
                setattr(mod, name, value)
        elif name in _ARCHIVE_EXPORTS:
            setattr(_archive_extract, name, value)
        elif name in _STAGING_EXPORTS:
            setattr(_package_staging, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        targets = _SHARED_SYNC_TARGETS.get(name)
        if targets is not None:
            for mod in targets:
                if hasattr(mod, name):
                    delattr(mod, name)
        elif name in _ARCHIVE_EXPORTS and hasattr(_archive_extract, name):
            delattr(_archive_extract, name)
        elif name in _STAGING_EXPORTS and hasattr(_package_staging, name):
            delattr(_package_staging, name)
        super().__delattr__(name)


sys.modules[__name__].__class__ = _CharacterPackageImportModule
