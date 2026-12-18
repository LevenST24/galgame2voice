"""Character package identity, display-name occupant, and own-voice clash helpers."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any

from galgame2voice.database.crud_modules.voice_profiles import update_voice_profile
from galgame2voice.database.models import VoiceProfileUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services.character_identity import (
    AmbiguousProfileName,
    identity_key,
    own_voice_name,
    select_profile,
)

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

logger = logging.getLogger("galgame2voice.services.character_package_clashes")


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
