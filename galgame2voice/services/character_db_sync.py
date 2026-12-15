"""Database synchronization, profile migration, and healing helpers for CharacterManager."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite
from galgame2voice.config import get_settings
from galgame2voice.schemas.character_manifest import clean_character_work
from galgame2voice.services.character_identity import (
    AmbiguousProfileName,
    CharacterIndex,
    identity_key,
    own_voice_name,
    select_profile,
)
from galgame2voice.services.character_package import CharacterPackage
from galgame2voice.utils.path_guard import to_project_relative_path

if TYPE_CHECKING:
    from galgame2voice.services.character_manager import CharacterManager

logger = logging.getLogger("galgame2voice.services.character_manager")

# Left in a deleted pack's backup folder: the profile id its memories and affection stay under.
DELETED_PROFILE_ID_FILE = ".deleted_profile_id"


def weight_needs_healing(w_path: str) -> bool:
    """Check actual files using the same bases as the engine path resolver."""
    from galgame2voice.utils.path_guard import resolve_weight_file_path

    if not w_path:
        return True
    path = Path(resolve_weight_file_path(w_path))
    if not path.is_absolute():
        path = get_settings().project_root / path
    return not path.is_file()

async def find_existing_profile_row(
    conn: aiosqlite.Connection,
    char_name: str,
    aliases: list[str] | None,
    *,
    package: CharacterPackage | None = None,
    index: CharacterIndex | None = None,
) -> Any | None:
    """Queries an existing voice_profile row by character name or configured aliases."""
    cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id;")
    all_rows = await cursor.fetchall()
    if index is None or package is None:
        return select_profile(all_rows, char_name, aliases or ())
    rows = [row for row in all_rows if index.resolve(row["name"]) is package]
    found = select_profile(rows, char_name, aliases or ())
    if found is not None:
        return found
    # A package renamed without an alias keeps its own row matched by package_id;
    # custom voices (package_id is NULL) and conflicting names are never claimed.
    target_pkg = identity_key(package.id)
    by_package = [
        row for row in all_rows
        if index.resolve(row["name"]) is None
        and not index.is_conflicting(row["name"])
        and "package_id" in row.keys() and row["package_id"]
        and identity_key(str(row["package_id"])) == target_pkg
    ]
    return by_package[0] if len(by_package) == 1 else None

def is_own_voice(row: Any, pkg: CharacterPackage, other_pkgs: list[CharacterPackage]) -> bool:
    """A voice the player made under the package's name: no package behind it, no clip or model from it.

    A row from before package_id existed still uses the package's clip or models, so it is adopted.
    """
    from galgame2voice.services.reference_origin import ReferenceOrigin, classify_reference_origin
    from galgame2voice.utils.path_guard import resolve_weight_file_path

    if "package_id" in row.keys() and row["package_id"]:
        return False
    origin = classify_reference_origin(row["ref_audio_path"], pkg, known_other_packages=other_pkgs)
    if origin in (ReferenceOrigin.EMPTY, ReferenceOrigin.PACKAGE_OWNED):
        return False
    folder = pkg.folder.resolve()
    for column in ("gpt_weights_path", "sovits_weights_path"):
        if not row[column]:
            continue
        path = Path(resolve_weight_file_path(row[column]))
        if not path.is_absolute():
            path = get_settings().project_root / path
        try:
            if path.resolve().is_relative_to(folder):
                return False
        except (OSError, ValueError):
            continue
    return True

async def rename_own_voice(conn: aiosqlite.Connection, row: Any, valid_pkgs: list[CharacterPackage]) -> None:
    """Keep both, as an import does: the player's voice moves to a new name, the package gets its own row."""
    cursor = await conn.execute("SELECT name FROM voice_profiles;")
    taken = {identity_key(other["name"]) for other in await cursor.fetchall()}
    taken.update(identity_key(pkg.name) for pkg in valid_pkgs)
    new_name = own_voice_name(row["name"], taken)
    await conn.execute(
        "UPDATE voice_profiles SET name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?;", (new_name, row["id"])
    )
    logger.info("角色包与自建音色同名，自建音色改名为「%s」：%s", new_name, row["name"])

def iter_default_emotion_candidates(
    manifest: Any,
    emotions: dict[str, Any] | None = None,
) -> list[tuple[str, Any]]:
    """
    Returns `(emotion_key, emotion_config)` pairs ordered by unified default priority:
    1. `manifest.default_emotion` (case-insensitive match against `emotions` keys,
       falling back to `normalize_emotion` synonym match if not directly matched);
    2. `"gentle"` (case-insensitive match);
    3. Remaining `emotions` entries in definition order.
    """
    from galgame2voice.services.character_manager import CharacterManager

    emo_map = emotions if emotions is not None else getattr(manifest, "emotions", None)
    if not emo_map:
        return []

    ordered_keys: list[str] = []

    def _add(key: str | None) -> None:
        if key is not None and key not in ordered_keys:
            ordered_keys.append(key)

    raw_default = getattr(manifest, "default_emotion", None) if manifest is not None else None
    if isinstance(raw_default, str) and raw_default.strip():
        direct_key = CharacterManager._match_emotion_key(emo_map, raw_default)
        if direct_key is not None:
            _add(direct_key)
        else:
            from galgame2voice.services.emotion_references import normalize_emotion
            _add(CharacterManager._match_emotion_key(emo_map, normalize_emotion(raw_default)))

    _add(CharacterManager._match_emotion_key(emo_map, "gentle"))

    for key in emo_map:
        _add(key)

    return [(key, emo_map[key]) for key in ordered_keys]


def resolve_package_profile_defaults(pkg: CharacterPackage) -> dict[str, Any]:
    """Resolves default reference audio, weights, and prompt settings for a package."""
    manifest = pkg.manifest
    candidates = iter_default_emotion_candidates(manifest)
    default_emo = None
    resolved_audio = None
    for _emo_key, cand_emo in candidates:
        cand_audio = pkg.resolve_audio_path(cand_emo.audio)
        if cand_audio is not None and cand_audio.is_file():
            default_emo = cand_emo
            resolved_audio = cand_audio
            break
    if default_emo is None and candidates:
        default_emo = candidates[0][1]
        resolved_audio = pkg.resolve_audio_path(default_emo.audio)

    if default_emo:
        ref_audio_str = to_project_relative_path(resolved_audio) if resolved_audio else default_emo.audio
        prompt_text = default_emo.text
        prompt_lang = default_emo.lang
    else:
        ref_audio_str = ""
        prompt_text = ""
        prompt_lang = "ja"

    gpt_weights = to_project_relative_path(pkg.resolve_weight_path("gpt_weights"))
    sovits_weights = to_project_relative_path(pkg.resolve_weight_path("sovits_weights"))
    system_prompt = pkg.system_prompt or manifest.system_prompt or ""

    return {
        "ref_audio_str": ref_audio_str,
        "prompt_text": prompt_text,
        "prompt_lang": prompt_lang,
        "gpt_weights": gpt_weights,
        "sovits_weights": sovits_weights,
        "system_prompt": system_prompt,
    }

def _build_profile_updates(
    cls,
    existing_row: Any,
    pkg: CharacterPackage,
    defaults: dict[str, Any],
    known_other_packages: Any = None,
) -> dict[str, Any]:
    """Compute changed values; the profile repository owns their SQL writes."""
    manifest = pkg.manifest
    ref_audio_str = defaults["ref_audio_str"]
    prompt_text = defaults["prompt_text"]
    prompt_lang = defaults["prompt_lang"]
    gpt_weights = defaults["gpt_weights"]
    sovits_weights = defaults["sovits_weights"]
    system_prompt = defaults["system_prompt"]

    current_ref = existing_row["ref_audio_path"] or ""
    current_gpt = existing_row["gpt_weights_path"] or ""
    current_sovits = existing_row["sovits_weights_path"] or ""
    current_prompt = existing_row["prompt_text"] or ""
    current_sys = existing_row["system_prompt"] or ""

    updates: dict[str, Any] = {}

    from galgame2voice.services.reference_origin import ReferenceOrigin, classify_reference_origin
    origin = classify_reference_origin(current_ref, pkg, known_other_packages=known_other_packages)

    ref_needs_update = False
    owned_emotion = None
    if origin in (ReferenceOrigin.EMPTY, ReferenceOrigin.CROSS_PACKAGE):
        ref_needs_update = True
    elif origin == ReferenceOrigin.PACKAGE_OWNED:
        current_reference = resolve_profile_reference(current_ref, pkg)
        if current_reference is None:
            ref_needs_update = True
        else:
            updates["ref_audio_path"] = to_project_relative_path(current_reference)
            owned_emotion = emotion_for_reference(pkg, current_reference)
    else:  # ReferenceOrigin.EXTERNAL_OR_CUSTOM
        ref_needs_update = False

    if ref_needs_update and ref_audio_str:
        updates["ref_audio_path"] = ref_audio_str

    if ref_needs_update and prompt_text:
        updates["prompt_text"] = prompt_text
        if prompt_lang:
            updates["prompt_lang"] = prompt_lang
    elif owned_emotion is not None:
        # The clip is the package's own, so the manifest's transcript for it is the truth:
        # an updated package (same file name, new audio or fixed text) must not keep the old one.
        updates["prompt_text"] = owned_emotion.text
        if owned_emotion.lang:
            updates["prompt_lang"] = owned_emotion.lang
    elif origin != ReferenceOrigin.EXTERNAL_OR_CUSTOM and not current_prompt.strip() and prompt_text:
        updates["prompt_text"] = prompt_text
        if prompt_lang:
            updates["prompt_lang"] = prompt_lang

    if gpt_weights and weight_needs_healing(current_gpt):
        updates["gpt_weights_path"] = gpt_weights

    if sovits_weights and weight_needs_healing(current_sovits):
        updates["sovits_weights_path"] = sovits_weights

    # 角色包是人设提示词的唯一权威源，DB 只是运行时读的镜像：
    # 不一致就覆盖，否则包里的更新永远进不了聊天链路。
    # 包内为空时保留 DB 值，避免同步把设定抹掉。
    if system_prompt and system_prompt != current_sys:
        updates["system_prompt"] = system_prompt

    char_desc = manifest.description or ""
    current_desc = existing_row["description"] or ""
    if char_desc and not current_desc.strip():
        updates["description"] = char_desc

    # A row found through an alias or the package id belongs to a renamed
    # package: keep its id (sessions, affection) and take the current name.
    # select_profile prefers an exact-name row, so no other row holds this name.
    updates["name"] = manifest.name

    # A rescan with identical values must not rewrite the row/timestamp.
    return {column: value for column, value in updates.items() if existing_row[column] != value}

def emotion_for_reference(pkg: CharacterPackage, reference: Path) -> Any:
    """The manifest emotion whose clip is this file, if any."""
    for emotion in pkg.manifest.emotions.values():
        path = pkg.resolve_audio_path(emotion.audio)
        try:
            if path is not None and path.resolve() == reference:
                return emotion
        except (OSError, ValueError):
            continue
    return None

def resolve_profile_reference(
    value: str,
    pkg: CharacterPackage,
    other_folders: set[Path] | None = None,
) -> Path | None:
    """Resolve explicit paths, never another package's same-named audio."""
    clean = value.strip().strip("\"'").replace("\\", "/")
    if not clean:
        return None
    path = Path(clean)
    settings = get_settings()

    candidates: list[Path] = []
    if path.is_absolute():
        candidates.append(path)
    else:
        candidates.extend([pkg.folder / path, settings.project_root / path, settings.audio_dir / path])

    if other_folders is None:
        try:
            mgr = CharacterManager.get_instance()
            other_folders = {
                Path(other.folder).resolve()
                for other in mgr.get_available_characters()
                if getattr(other, "folder", None) and getattr(other, "id", None) != getattr(pkg, "id", None)
            }
        except Exception:
            other_folders = set()

    for cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.is_file():
                if other_folders and any(resolved == of or resolved.is_relative_to(of) for of in other_folders):
                    continue
                return resolved
        except (OSError, ValueError):
            pass
    return None

async def _update_existing_profile(
    cls,
    conn: aiosqlite.Connection,
    existing_row: Any,
    pkg: CharacterPackage,
    defaults: dict[str, Any],
    known_other_packages: Any = None,
) -> bool:
    """Idempotently updates existing voice_profile row with healed paths and prompt updates."""
    updates = await asyncio.to_thread(build_profile_updates, existing_row, pkg, defaults, known_other_packages)
    needs_pkg_id = "package_id" in existing_row.keys() and existing_row["package_id"] != pkg.id
    if updates:
        from galgame2voice.database.crud_modules.voice_profiles import update_voice_profile
        from galgame2voice.database.models import VoiceProfileUpdate

        await update_voice_profile(conn, existing_row["id"], VoiceProfileUpdate(**updates))
    if needs_pkg_id:
        await conn.execute("UPDATE voice_profiles SET package_id = ? WHERE id = ?;", (pkg.id, existing_row["id"]))
    return bool(updates or needs_pkg_id)

async def insert_new_profile(
    conn: aiosqlite.Connection,
    char_name: str,
    manifest: Any,
    defaults: dict[str, Any],
    is_default_val: int,
) -> int:
    """Inserts a new voice_profile record from character package manifest and defaults."""
    from galgame2voice.database.crud_modules.voice_profiles import create_voice_profile
    from galgame2voice.database.models import VoiceProfileCreate

    created = await create_voice_profile(conn, VoiceProfileCreate(
        name=char_name, description=manifest.description,
        gpt_weights_path=defaults["gpt_weights"], sovits_weights_path=defaults["sovits_weights"],
        ref_audio_path=defaults["ref_audio_str"], prompt_text=defaults["prompt_text"],
        # The reference clip may be Chinese or English; the voiced lines are Japanese.
        prompt_lang=defaults["prompt_lang"], text_lang="ja",
        system_prompt=defaults["system_prompt"], is_default=bool(is_default_val),
    ))
    await conn.execute("UPDATE voice_profiles SET package_id = ? WHERE id = ?;", (manifest.id, created.id))
    return created.id

async def adopt_deleted_profile_data(
    conn: aiosqlite.Connection, pkg: CharacterPackage, new_id: int,
) -> None:
    """A pack moved back from data/deleted_characters gets its memories and affection back.

    Deleting a pack voice keeps both under the old profile id and leaves that id in the
    moved folder, so putting the folder back and rescanning picks up where the player left.
    """
    marker = pkg.folder_path / DELETED_PROFILE_ID_FILE
    try:
        old_id = int(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    cur = await conn.execute("SELECT 1 FROM voice_profiles WHERE id = ?;", (old_id,))
    if old_id != new_id and await cur.fetchone() is None:
        for table in ("user_memories", "character_affection"):
            await conn.execute(
                f"UPDATE {table} SET character_id = ? WHERE character_id = ?;", (new_id, old_id)
            )
    try:
        marker.unlink()
    except OSError:
        pass

async def sync_with_db(manager: CharacterManager, conn: aiosqlite.Connection) -> int:
    """
    Idempotently syncs/upserts discovered character packages into SQLite voice_profiles
    table without mutating or corrupting existing user configurations or settings.
    Returns the count of synced/updated profiles. Missing packages never imply deletion.
    """
    manager._ensure_discovered()

    with manager._catalog_lock:
        valid_pkgs = [pkg for pkg in manager._packages.values() if pkg.is_valid]
        index = manager._identity_index
    # Deterministic default order: prioritize packages marked with is_default=True, then by name
    def _pkg_sort_key(p: CharacterPackage) -> tuple[int, str]:
        is_def = getattr(p.manifest, "is_default", False)
        return (0 if is_def else 1, p.name)

    valid_pkgs = sorted(valid_pkgs, key=_pkg_sort_key)

    from galgame2voice.database.migrations import _add_column_if_missing
    from galgame2voice.database.session import immediate_transaction

    async with immediate_transaction(conn):
        await _add_column_if_missing(conn, "voice_profiles", "package_id", "TEXT DEFAULT NULL")
        cur = await conn.execute("SELECT COUNT(*) FROM voice_profiles;")
        count_row = await cur.fetchone()
        existing_count = count_row[0] if count_row else 0

        synced_count = 0

        # Check if an active default already exists
        cur_def = await conn.execute("SELECT COUNT(*) FROM voice_profiles WHERE is_default = 1;")
        has_default_row = await cur_def.fetchone()
        has_default = bool(has_default_row and has_default_row[0] > 0)

        for pkg in valid_pkgs:
            manifest = pkg.manifest
            char_name = manifest.name
            if index.resolve(char_name) is not pkg:
                logger.warning("角色名称存在冲突，保留现有配置并跳过同步：%s (%s)", char_name, pkg.id)
                continue
            other_pkgs = [p for p in valid_pkgs if p is not pkg]
            try:
                while True:
                    existing_row = await find_existing_profile_row(
                        conn, char_name, [pkg.id, *manifest.aliases], package=pkg, index=index,
                    )
                    if existing_row is None or not await asyncio.to_thread(
                        is_own_voice, existing_row, pkg, other_pkgs
                    ):
                        break
                    await rename_own_voice(conn, existing_row, valid_pkgs)
            except AmbiguousProfileName as exc:
                logger.warning("%s", exc)
                continue
            defaults = await asyncio.to_thread(resolve_package_profile_defaults, pkg)

            if existing_row:
                if await update_existing_profile(conn, existing_row, pkg, defaults, known_other_packages=other_pkgs):
                    synced_count += 1
            else:
                is_default_val = 0
                if not has_default and (getattr(manifest, "is_default", False) or existing_count == 0):
                    is_default_val = 1
                    has_default = True

                new_id = await insert_new_profile(conn, char_name, manifest, defaults, is_default_val)
                await adopt_deleted_profile_data(conn, pkg, new_id)
                existing_count += 1
                synced_count += 1

        from galgame2voice.database.crud_modules.voice_profiles import invalidate_profiles_after_commit

        # A new catalog may change emotion references without a DB row delta.
        await invalidate_profiles_after_commit(conn)

    return synced_count

