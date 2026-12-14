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
import sqlite3
import tempfile
import time
from typing import Any

from galgame2voice.config import get_settings
from galgame2voice.database.crud_modules.voice_profiles import update_voice_profile
from galgame2voice.database.models import VoiceProfileUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services.character_archive_extract import _ImportValidationError, _rmtree_force
from galgame2voice.services.character_behavior import clear_behavior_config_cache
from galgame2voice.services.character_identity import (
    AmbiguousProfileName,
    DuplicateCharacterId,
    identity_key,
    own_voice_name,
    owned_package_for_profile,
    select_profile,
)
from galgame2voice.services.character_manager import CharacterPackage, format_invalid_package_warning
from galgame2voice.services.character_voice_catalog import _move_folder, _resolved_path
from galgame2voice.utils.path_guard import contains_traversal_payload

_VOICE_FILE_COLUMNS = ("gpt_weights_path", "sovits_weights_path", "ref_audio_path")
_OWN_VOICE_COLS = (
    "name",
    "description",
    "gpt_weights_path",
    "sovits_weights_path",
    "ref_audio_path",
    "prompt_text",
    "prompt_lang",
    "text_lang",
    "system_prompt",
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


def _keep_left_out_files(target: Path, backup: Path, used_elsewhere: set[str], carried: set[Path]) -> None:
    """Link back from the backup the files the update left out that are still needed.

    That is the weights the new manifest names (an update may skip the large model files) and
    files other voices use. Links, never moves: the backup must stay whole for a rollback.
    Files kept only for other voices go into carried, so the character's own voice moves off them.
    """
    try:
        raw = json.loads(read_manifest_text(target / "manifest.json"))
    except (OSError, ValueError):
        raw = None
    named = set()
    if isinstance(raw, dict):
        for key in ("gpt_weights", "sovits_weights"):
            if isinstance(value := raw.get(key), str) and (safe_rel := _safe_relative_package_path(value)):
                named.add(safe_rel)
    root, old_root = target.resolve(), backup.resolve()
    for rel in named | used_elsewhere:
        if _safe_relative_package_path(rel) is None:
            continue
        dest, src = target / rel, backup / rel
        try:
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
        if rel not in named:
            carried.add(dest_path)


def _place_packages(
    staged: list[tuple[str, Path]],
    chars_dir: Path,
    backup_root: Path,
    placed: list[Path],
    backups: list[tuple[Path, Path]],
    used_elsewhere: dict[str, set[str]],
    carried: set[Path],
) -> None:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    for folder_name, src_dir in staged:
        backup = _backup_installed_folder(folder_name, chars_dir, backup_root, backups, ts)
        target = chars_dir / folder_name
        _move_folder(src_dir, target)
        placed.append(target)
        if backup is not None:
            _keep_left_out_files(target, backup, used_elsewhere.get(folder_name, set()), carried)


def _retire_other_folders(
    folder_names: list[str], chars_dir: Path, backup_root: Path, backups: list[tuple[Path, Path]]
) -> None:
    """Move aside folders that already use a staged package's display name."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    for folder_name in folder_names:
        _backup_installed_folder(folder_name, chars_dir, backup_root, backups, ts)


def _manifest_display_name(pkg_dir: Path) -> str:
    try:
        raw = json.loads(read_manifest_text(pkg_dir / "manifest.json"))
    except (OSError, UnicodeDecodeError, ValueError):
        return ""
    name = raw.get("name") if isinstance(raw, dict) else None
    return name.strip() if isinstance(name, str) else ""


def _display_name_occupants(staged: list[tuple[str, Path]], chars_dir: Path) -> list[tuple[str, str]]:
    """(display name, installed folder) when another folder on disk already has that name."""
    installed: dict[str, str] = {}
    try:
        entries = [item for item in chars_dir.iterdir() if item.is_dir()]
    except OSError:
        entries = []
    for item in entries:
        if key := identity_key(name := _manifest_display_name(item)):
            installed.setdefault(key, item.name)
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for folder_name, src_dir in staged:
        name = _manifest_display_name(src_dir)
        taken = installed.get(identity_key(name), "") if name else ""
        if taken and taken != folder_name and taken not in seen:
            seen.add(taken)
            found.append((name, taken))
    return found


def _missing_character_audio(path: str) -> bool:
    """A reference that lived under characters/ and is no longer there."""
    raw = path.strip().strip("\"'")
    if not raw:
        return False
    settings = get_settings()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = settings.project_root / candidate
    try:
        resolved = candidate.resolve()
        root = settings.characters_dir.resolve()
    except OSError:
        return False
    if resolved != root and not resolved.is_relative_to(root):
        return False
    return not resolved.is_file()


def _manifest_id_key(pkg_dir: Path) -> str | None:
    manifest_file = pkg_dir / "manifest.json"
    if not manifest_file.is_file():
        return None
    try:
        raw = json.loads(read_manifest_text(manifest_file))
    except Exception:
        return None
    pkg_id = raw.get("id") if isinstance(raw, dict) else None
    return (identity_key(pkg_id) or None) if isinstance(pkg_id, str) else None


def _target_installed_folders(staged: list[tuple[str, Path]], chars_dir: Path) -> list[tuple[str, Path]]:
    """Send an update of an installed character to that character's folder.

    The folder name comes from the zip's file name, so 「爱丽丝 (1).zip」 for the installed
    「爱丽丝」 would land in a second folder and fail as a duplicate id. Matching by manifest id
    turns it into the usual 「已有同名角色包」 question, and overwrite replaces the right folder.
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


def _staged_identities(staged: list[tuple[str, Path]]) -> list[tuple[str, str, list[str]]]:
    """Name, id, and id plus aliases from each staged manifest; a broken manifest is left to validation."""
    found: list[tuple[str, str, list[str]]] = []
    for _folder, src_dir in staged:
        try:
            data = json.loads(read_manifest_text(src_dir / "manifest.json"))
        except (OSError, ValueError):
            continue
        raw_name = data.get("name") if isinstance(data, dict) else None
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        raw_aliases = data.get("aliases")
        aliases = [a for a in raw_aliases if isinstance(a, str) and a.strip()] if isinstance(raw_aliases, list) else []
        raw_id = data.get("id")
        package_id = raw_id if isinstance(raw_id, str) else ""
        found.append((raw_name.strip(), package_id, [x for x in (package_id, *aliases) if x]))
    return found


async def _own_voice_clashes(staged: list[tuple[str, Path]], char_mgr: Any) -> list[dict[str, Any]]:
    """Voices the user made that a new package would take over: same name or alias, no package behind them."""
    identities = await asyncio.to_thread(_staged_identities, staged)
    if not identities:
        return []
    async with get_db() as conn:
        cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id;")
        rows = await cursor.fetchall()
    own_rows = [row for row in rows if char_mgr.get_character(row["name"]) is None]
    clashes: list[dict[str, Any]] = []
    for name, package_id, aliases in identities:
        if char_mgr.get_character(name) is not None:
            continue  # An update of an installed package keeps its own voice.
        rest = list(own_rows)
        while rest:
            try:
                row = select_profile(rest, name, aliases)
            except AmbiguousProfileName:
                break  # Sync already refuses to touch an ambiguous name.
            if row is None:
                break
            rest = [r for r in rest if r["id"] != row["id"]]
            if all(c["profile_id"] != row["id"] for c in clashes):
                clashes.append(
                    {
                        "package": name,
                        "package_id": package_id,
                        "profile_id": row["id"],
                        "profile_name": row["name"],
                        "snap": dict(row),
                    }
                )
    return clashes


async def _rename_own_voices(clashes: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """Move each clashing voice out of the package's way; returns (id, old name) to undo."""
    renamed: list[tuple[int, str]] = []
    async with get_db() as conn:
        cursor = await conn.execute("SELECT name FROM voice_profiles;")
        taken = {identity_key(row["name"]) for row in await cursor.fetchall()}
        taken.update(identity_key(c["package"]) for c in clashes)
        for clash in clashes:
            new_name = own_voice_name(clash["profile_name"], taken)
            await conn.execute(
                "UPDATE voice_profiles SET name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?;",
                (new_name, clash["profile_id"]),
            )
            renamed.append((clash["profile_id"], clash["profile_name"]))
            clash["renamed_to"] = new_name
        await conn.commit()
    return renamed


async def _claim_own_voices(clashes: list[dict[str, Any]]) -> None:
    """Mark each clashing voice as the package's, so the rescan takes it over instead of keeping both."""
    async with get_db() as conn:
        for clash in clashes:
            await conn.execute(
                "UPDATE voice_profiles SET package_id = ? WHERE id = ?;", (clash["package_id"], clash["profile_id"])
            )
        await conn.commit()


async def _restore_own_voices(snapshots: list[dict[str, Any]]) -> None:
    if not snapshots:
        return
    async with get_db() as conn:
        for snap in snapshots:
            try:
                await update_voice_profile(
                    conn, snap["id"], VoiceProfileUpdate(**{k: snap[k] for k in _OWN_VOICE_COLS})
                )
            except sqlite3.IntegrityError:
                logger.warning("导入失败后无法恢复音色原名：%s", snap["name"])
            await conn.execute(
                "UPDATE voice_profiles SET package_id = ? WHERE id = ?;", (snap.get("package_id"), snap["id"])
            )
        await conn.commit()


def _validate_placed_packages(mgr: Any, placed: list[Path], out_pkgs: list[CharacterPackage]) -> None:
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
        raise _ImportValidationError(format_invalid_package_warning(invalid) or "导入的角色包不合格。")
    for pkg in resolved:
        if mgr.get_character(pkg.name) is not pkg:
            raise _ImportValidationError(
                f"角色包「{pkg.folder.name}」的角色名「{pkg.name}」与已有角色冲突，请修改 manifest.json 中的 name 或覆盖原角色包。"
            )
    out_pkgs.clear()
    out_pkgs.extend(resolved)
