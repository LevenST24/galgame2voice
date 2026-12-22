"""Character package staging, backup/restore, rollback, and own-voice clash reconciliation."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_manifest import is_manifest_weight_undeclared, read_manifest_text
from galgame2voice.services.character_archive_extract import _ImportValidationError, _rmtree_force
from galgame2voice.services.character_behavior import clear_behavior_config_cache
from galgame2voice.services.character_identity import (
    DuplicateCharacterId,
    identity_key,
    owned_package_for_profile,
)
from galgame2voice.services.character_manager import (
    CharacterManager,
    CharacterPackage,
    format_invalid_package_warning,
)
from galgame2voice.services.character_package_clashes import (
    _OWN_VOICE_COLS as _OWN_VOICE_COLS,
    _claim_own_voices as _claim_own_voices,
    _display_name_occupants as _display_name_occupants,
    _manifest_display_name as _manifest_display_name,
    _manifest_id_key as _manifest_id_key,
    _own_voice_clashes as _own_voice_clashes,
    _rename_own_voices as _rename_own_voices,
    _restore_own_voices as _restore_own_voices,
    _staged_identities as _staged_identities,
)
from galgame2voice.services.character_voice_catalog import _move_folder, _resolved_path
from galgame2voice.utils.path_guard import contains_traversal_payload, is_missing_character_file

_VOICE_FILE_COLUMNS = ("gpt_weights_path", "sovits_weights_path", "ref_audio_path")
_WEIGHT_FIELD_COLUMNS = (
    ("gpt_weights", "gpt_weights_path"),
    ("sovits_weights", "sovits_weights_path"),
)

logger = logging.getLogger("galgame2voice.services.character_package_staging")


def _backup_installed_folder(
    folder_name: str,
    chars_dir: Path,
    backup_root: Path,
    backups: list[tuple[Path, Path]],
    ts: str,
) -> Path | None:
    target = chars_dir / folder_name
    if not target.exists():
        return None
    backup_root.mkdir(parents=True, exist_ok=True)
    # One backup per package: repeated overwrites of multi-GB packages would otherwise fill the disk unseen.
    older = re.compile(rf"{re.escape(folder_name)}-\d{{8}}-\d{{6}}")
    for old in backup_root.iterdir():
        if old.is_dir() and older.fullmatch(old.name):
            _rmtree_force(old)
    backup = backup_root / f"{folder_name}-{ts}"
    _move_folder(target, backup)
    backups.append((target, backup))
    return backup


async def _files_other_voices_use(folder_names: list[str], chars_dir: Path, char_mgr: Any) -> dict[str, set[str]]:
    """Files in each folder that a voice other than that folder's own character points at, relative to the folder."""
    async with get_db() as conn:
        cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id;")
        rows = [dict(row) for row in await cursor.fetchall()]

    def _scan() -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for folder_name in folder_names:
            folder = (chars_dir / folder_name).resolve()
            for row in rows:
                own = owned_package_for_profile(row, rows, char_mgr)
                if own is not None and Path(own.folder_path).resolve() == folder:
                    continue  # The character's own voice follows the new manifest.
                for key in _VOICE_FILE_COLUMNS:
                    used = _resolved_path(row.get(key))
                    if used is not None and used != folder and used.is_relative_to(folder):
                        found.setdefault(folder_name, set()).add(used.relative_to(folder).as_posix())
        return found

    return await asyncio.to_thread(_scan)


def _safe_relative_package_path(value: str) -> str | None:
    """Return a clean package-relative POSIX path, or None before touching the filesystem."""
    clean = re.sub(r"^[\s\"']+|[\s\"']+$", "", value)
    if not clean or contains_traversal_payload(clean):
        return None
    norm = clean.replace("\\", "/")
    path = Path(norm)
    if path.is_absolute() or path.anchor or ":" in norm or not path.parts or ".." in path.parts:
        return None
    return path.as_posix()


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _has_link_component(base: Path, rel: str) -> bool:
    cur = base
    for part in Path(rel).parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            return True
    return False


def _regular_package_relative_path(raw_value: Any, folder: Path) -> str | None:
    """Return a clean relative POSIX path when ``raw_value`` points to a regular file inside ``folder``."""
    if not isinstance(raw_value, str):
        return None
    clean = raw_value.strip().strip("\"'")
    if not clean:
        return None
    candidate = Path(clean)
    if not candidate.is_absolute():
        candidate = Path(get_settings().project_root) / candidate
    try:
        if _is_link_or_junction(candidate):
            return None
        resolved = candidate.resolve()
        if resolved == folder or not resolved.is_relative_to(folder) or not resolved.is_file():
            return None
        rel_path = resolved.relative_to(folder)
        if _has_link_component(folder, rel_path.as_posix()):
            return None
        return rel_path.as_posix()
    except OSError:
        return None


async def _own_voice_weights_in_folders(
    folder_names: list[str], chars_dir: Path, char_mgr: Any
) -> dict[str, dict[str, str]]:
    """Package-relative regular weight files each folder's own character profile currently uses."""
    if not folder_names:
        return {}
    async with get_db() as conn:
        cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id;")
        rows = [dict(row) for row in await cursor.fetchall()]

    def _scan() -> dict[str, dict[str, str]]:
        found: dict[str, dict[str, str]] = {}
        for folder_name in folder_names:
            folder = (chars_dir / folder_name).resolve()
            owner_row = None
            for row in rows:
                own = owned_package_for_profile(row, rows, char_mgr)
                if own is not None and Path(own.folder_path).resolve() == folder:
                    owner_row = row
                    break
            if owner_row is None and (folder_id := _manifest_id_key(folder)) is not None:
                by_pkg_id = [
                    row
                    for row in rows
                    if row.get("package_id")
                    and identity_key(str(row["package_id"])) == folder_id
                    and char_mgr.get_character(str(row.get("name") or "")) is None
                ]
                if len(by_pkg_id) == 1:
                    owner_row = by_pkg_id[0]
            if owner_row is None:
                continue
            weights: dict[str, str] = {}
            for field_key, col in _WEIGHT_FIELD_COLUMNS:
                if (rel := _regular_package_relative_path(owner_row.get(col), folder)) is not None:
                    weights[field_key] = rel
            if weights:
                found[folder_name] = weights
        return found

    return await asyncio.to_thread(_scan)


def _profile_missing_voice_weights(pkg: CharacterPackage, profile: Any) -> bool:
    """True when GPT or SoVITS does not resolve to an existing file after applying undeclared-weight fallback."""
    missing = CharacterManager._weight_needs_healing
    for field_key, profile_attr in _WEIGHT_FIELD_COLUMNS:
        if is_manifest_weight_undeclared(getattr(pkg.manifest, field_key, None)):
            weight_path = (getattr(profile, profile_attr, "") or "").strip()
        else:
            weight_path = pkg.resolve_weight_path(field_key)
        if missing(weight_path):
            return True
    return False


def _keep_left_out_files(
    target: Path,
    backup: Path,
    used_elsewhere: set[str],
    carried: set[Path],
    own_weights: dict[str, str] | None = None,
) -> None:
    """Link back from the backup the files the update left out that are still needed.

    That is the weights the new manifest names (an update may skip the large model files),
    the character's own configured weights when the new manifest leaves a slot undeclared
    and both packs share the same manifest id, and files other voices use. Links, never moves:
    the backup must stay whole for a rollback. Only files kept solely for other voices go into
    carried, so the character's own voice moves off them.
    """
    try:
        raw = json.loads(read_manifest_text(target / "manifest.json"))
    except (OSError, ValueError):
        raw = None
    new_id = _manifest_id_key(target)
    same_character = new_id is not None and new_id == _manifest_id_key(backup)
    named: set[str] = set()
    preserved_own: set[str] = set()
    if isinstance(raw, dict):
        for key in ("gpt_weights", "sovits_weights"):
            raw_val = raw.get(key)
            if not is_manifest_weight_undeclared(raw_val):
                if isinstance(raw_val, str) and (safe_rel := _safe_relative_package_path(raw_val)):
                    named.add(safe_rel)
            elif same_character and own_weights:
                if isinstance(own_val := own_weights.get(key), str) and (
                    safe_rel := _safe_relative_package_path(own_val)
                ):
                    preserved_own.add(safe_rel)
    root, old_root = target.resolve(), backup.resolve()
    for rel in named | preserved_own | used_elsewhere:
        if _safe_relative_package_path(rel) is None:
            continue
        dest, src = target / rel, backup / rel
        try:
            if _has_link_component(backup, rel):
                continue
            dest_path, src_path = dest.resolve(), src.resolve()
            if not dest_path.is_relative_to(root) or not src_path.is_relative_to(old_root):
                continue
            if dest.exists() or not src_path.is_file():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                dest.hardlink_to(src_path)
            except OSError:
                try:
                    shutil.copyfile(src_path, dest)
                except OSError:
                    dest.unlink(missing_ok=True)
                    raise
        except OSError as exc:
            logger.warning("更新角色包时没能保留旧文件 %s：%s", rel, exc)
            continue
        if rel not in named and rel not in preserved_own:
            carried.add(dest_path)


def _place_packages(
    staged: list[tuple[str, Path]],
    chars_dir: Path,
    backup_root: Path,
    placed: list[Path],
    backups: list[tuple[Path, Path]],
    used_elsewhere: dict[str, set[str]],
    carried: set[Path],
    own_weights: dict[str, dict[str, str]] | None = None,
) -> None:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    for folder_name, src_dir in staged:
        backup = _backup_installed_folder(folder_name, chars_dir, backup_root, backups, ts)
        target = chars_dir / folder_name
        _move_folder(src_dir, target)
        placed.append(target)
        if backup is not None:
            _keep_left_out_files(
                target,
                backup,
                used_elsewhere.get(folder_name, set()),
                carried,
                (own_weights or {}).get(folder_name),
            )


def _retire_other_folders(
    folder_names: list[str], chars_dir: Path, backup_root: Path, backups: list[tuple[Path, Path]]
) -> None:
    """Move aside folders that already use a staged package's display name."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    for folder_name in folder_names:
        _backup_installed_folder(folder_name, chars_dir, backup_root, backups, ts)


def _missing_character_audio(path: str) -> bool:
    """A reference that lived under characters/ and is no longer there."""
    return is_missing_character_file(path, settings=get_settings())


def _belongs_to_another_character(installed: Path, src_dir: Path, new_id: str) -> bool:
    """Whether the folder holds a character that shares neither id nor display name with the new package."""
    old_id, old_name = _manifest_id_key(installed), identity_key(_manifest_display_name(installed))
    return bool(old_id and old_name) and old_id != new_id and old_name != identity_key(_manifest_display_name(src_dir))


def _free_folder_name(base: str, chars_dir: Path, taken: set[str]) -> str:
    used = {name.casefold() for name in taken}
    number = 2
    while (name := f"{base} ({number})").casefold() in used or (chars_dir / name).exists():
        number += 1
    return name


def _target_installed_folders(staged: list[tuple[str, Path]], chars_dir: Path) -> list[tuple[str, Path]]:
    """Send an update of an installed character to that character's folder.

    The folder name comes from the zip's file name, so 「爱丽丝 (1).zip」 for the installed
    「爱丽丝」 would land in a second folder and fail as a duplicate id. Matching by manifest id
    turns it into the usual 「已有同名角色包」 question, and overwrite replaces the right folder.
    The other way round, two authors may both send 「角色包.zip」: a different character that would
    land in an occupied folder gets a numbered folder of its own instead of replacing the first one.
    """
    installed: dict[str, str | None] = {}
    try:
        for item in chars_dir.iterdir():
            if item.is_dir() and (key := _manifest_id_key(item)):
                installed[key] = None if key in installed else item.name
    except OSError:
        return staged
    if not installed:
        return staged
    taken = {name for name, _ in staged}
    result: list[tuple[str, Path]] = []
    for folder_name, src_dir in staged:
        key = _manifest_id_key(src_dir)
        current = installed.get(key) if key else None
        if current and current != folder_name and current not in taken:
            taken.discard(folder_name)
            taken.add(current)
            folder_name = current
        elif key and _belongs_to_another_character(chars_dir / folder_name, src_dir, key):
            taken.discard(folder_name)
            folder_name = _free_folder_name(folder_name, chars_dir, taken)
            taken.add(folder_name)
        result.append((folder_name, src_dir))
    return result


def _clear_for_restore(target: Path) -> bool:
    """Empty the spot a backup goes back to. Files another program still holds are moved aside with their folder."""
    for attempt in range(3):
        if attempt:
            time.sleep(0.25)
        _rmtree_force(target)
        if not target.exists():
            return True
    temp_root = get_settings().data_dir / "character_import"
    aside: Path | None = None
    try:
        temp_root.mkdir(parents=True, exist_ok=True)
        aside = Path(tempfile.mkdtemp(prefix="imp-", dir=str(temp_root)))
        os.rename(target, aside / target.name)
    except OSError as exc:
        if aside is not None:
            _rmtree_force(aside)
        logger.warning("Could not clear %s to restore its backup: %s", target, exc)
        return False
    return True


async def _rollback_and_rescan(
    placed: list[Path], backups: list[tuple[Path, Path]], catalog: Any, char_mgr: Any
) -> None:
    def _undo_fs() -> None:
        for target in placed:
            _rmtree_force(target)
        for orig_target, backup in reversed(backups):
            # A rename never lands inside a folder that is still there; on failure the backup stays where it is.
            if backup.exists() and _clear_for_restore(orig_target):
                try:
                    _move_folder(backup, orig_target)
                except OSError as exc:
                    logger.warning("Could not restore %s from %s: %s", orig_target, backup, exc)

    await asyncio.to_thread(_undo_fs)
    try:
        await catalog.rescan_packages_unlocked(character_manager=char_mgr, db_factory=get_db)
    except DuplicateCharacterId:
        pass
    finally:
        clear_behavior_config_cache()


def _validate_placed_packages(mgr: Any, placed: list[Path], out_pkgs: list[CharacterPackage], *, own_work: bool = False) -> None:
    with mgr._catalog_lock:
        by_folder = {pkg.folder.resolve(): pkg for pkg in mgr._packages.values()}
    resolved, invalid = [], []
    for target in placed:
        pkg = by_folder.get(target.resolve())
        if pkg is None:
            raise _ImportValidationError(f"角色包「{target.name}」缺少有效的 manifest.json。")
        resolved.append(pkg)
        if not pkg.is_valid:
            invalid.append(pkg)
    if invalid:
        reason = format_invalid_package_warning(invalid) or "导入的角色包不合格。"
        hint = "" if own_work else "如果这个角色包是别人给你的，请把这段提示发给对方修改。"
        raise _ImportValidationError(f"{reason}{hint}")
    for pkg in resolved:
        if mgr.get_character(pkg.name) is not pkg:
            raise _ImportValidationError(
                f"角色包「{pkg.folder.name}」的角色名「{pkg.name}」与已有角色冲突，请修改 manifest.json 中的 name 或覆盖原角色包。"
            )
    out_pkgs.clear()
    out_pkgs.extend(resolved)
