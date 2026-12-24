"""
Voice profile CRUD operations for SQLite persistence in galgame2voice.
"""

import json
import logging
import sqlite3
from typing import Any

import aiosqlite

from galgame2voice.database.models import (
    VoiceProfileCreate,
    VoiceProfileResponse,
    VoiceProfileUpdate,
)
from galgame2voice.database.session import immediate_transaction
from galgame2voice.database.commit_hooks import after_commit

logger = logging.getLogger("galgame2voice.database.crud_modules.voice_profiles")

_UPDATE_COLUMNS = frozenset({
    "name", "description", "gpt_weights_path", "sovits_weights_path", "ref_audio_path",
    "prompt_text", "prompt_lang", "text_lang", "system_prompt", "player_role", "voice_lang", "is_default",
})

__all__ = [
    "list_voice_profiles",
    "get_voice_profile",
    "get_voice_profile_by_name",
    "get_active_voice_profile",
    "create_voice_profile",
    "update_voice_profile",
    "set_active_voice_profile",
    "delete_voice_profile",
    "find_deleted_profile_id",
    "reclaim_deleted_profile",
]


def _row_to_voice_profile(row: aiosqlite.Row | None) -> VoiceProfileResponse | None:
    """Helper to convert a SQLite Row to VoiceProfileResponse with normalized boolean is_default."""
    if not row:
        return None
    d = dict(row)
    d["is_default"] = bool(d.get("is_default", 0))
    return VoiceProfileResponse(**d)


async def invalidate_profiles_after_commit(conn: aiosqlite.Connection) -> None:
    """A profile/settings/package write invalidates all selectors in its DB."""
    db_path = getattr(conn, "_db_path", None)
    if db_path is None:
        cursor = await conn.execute("PRAGMA database_list;")
        rows = await cursor.fetchall()
        db_path = next((row[2] for row in rows if row[1] == "main"), None)
    path = str(db_path) if db_path else None

    def invalidate() -> None:
        from galgame2voice.services import voice_resolver

        resolver = voice_resolver._GLOBAL_VOICE_RESOLVER
        if resolver is not None:
            resolver.invalidate(db_path=path)

    after_commit(conn, invalidate, key=("voice_profiles", path))


async def list_voice_profiles(conn: aiosqlite.Connection) -> list[VoiceProfileResponse]:
    """Lists all voice profiles with user/pack profiles first and built-in profiles last."""
    from galgame2voice.services.builtin_characters import is_builtin_profile

    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id ASC;")
    rows = await cursor.fetchall()
    profiles = [p for r in rows if (p := _row_to_voice_profile(r)) is not None]
    profiles.sort(key=lambda p: (1 if is_builtin_profile(p) else 0, p.id))
    return profiles


async def get_voice_profile(conn: aiosqlite.Connection, profile_id: int) -> VoiceProfileResponse | None:
    """Fetches a voice profile by its ID."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM voice_profiles WHERE id = ?;", (profile_id,))
    row = await cursor.fetchone()
    return _row_to_voice_profile(row)


async def get_voice_profile_by_name(conn: aiosqlite.Connection, name: str) -> VoiceProfileResponse | None:
    """Fetches a voice profile by character or profile name."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM voice_profiles WHERE name = ? LIMIT 1;", (name,))
    row = await cursor.fetchone()
    return _row_to_voice_profile(row)


async def get_active_voice_profile(conn: aiosqlite.Connection) -> VoiceProfileResponse | None:
    """Retrieves the currently active voice profile from settings with fallback to default.

    Built-in characters are never returned as the global active or default voice.
    """
    from galgame2voice.services.builtin_characters import is_builtin_profile

    conn.row_factory = aiosqlite.Row
    try:
        cursor = await conn.execute("SELECT active_voice_profile_id FROM settings WHERE id = 1;")
        row = await cursor.fetchone()
        if row and row["active_voice_profile_id"]:
            profile = await get_voice_profile(conn, row["active_voice_profile_id"])
            if profile and not is_builtin_profile(profile):
                return profile
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        try:
            cursor = await conn.execute("SELECT value FROM settings WHERE key = 'active_voice_profile_id';")
            row = await cursor.fetchone()
            if row and row[0]:
                profile = await get_voice_profile(conn, int(row[0]))
                if profile and not is_builtin_profile(profile):
                    return profile
        except (sqlite3.OperationalError, aiosqlite.OperationalError, ValueError):
            pass

    # Fallback to is_default = 1 (excluding built-in characters)
    cursor = await conn.execute("SELECT * FROM voice_profiles WHERE is_default = 1 ORDER BY id ASC;")
    for row in await cursor.fetchall():
        profile = _row_to_voice_profile(row)
        if profile and not is_builtin_profile(profile):
            return profile

    # Fallback to first available non-builtin profile
    cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id ASC;")
    for row in await cursor.fetchall():
        profile = _row_to_voice_profile(row)
        if profile and not is_builtin_profile(profile):
            return profile
    return None


async def create_voice_profile(
    conn: aiosqlite.Connection, profile: VoiceProfileCreate, *, profile_id: int | None = None
) -> VoiceProfileResponse:
    """Inserts a new voice profile record; ``profile_id`` is the free id of a deleted character that comes back."""
    conn.row_factory = aiosqlite.Row
    async with immediate_transaction(conn):
        if profile.is_default:
            await conn.execute("UPDATE voice_profiles SET is_default = 0;")

        cursor = await conn.execute("""
            INSERT INTO voice_profiles (
                id, name, description, gpt_weights_path, sovits_weights_path,
                ref_audio_path, prompt_text, prompt_lang, text_lang, system_prompt, is_default
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, (
            profile_id, profile.name, profile.description, profile.gpt_weights_path,
            profile.sovits_weights_path, profile.ref_audio_path,
            profile.prompt_text, profile.prompt_lang, profile.text_lang,
            profile.system_prompt, 1 if profile.is_default else 0
        ))
        new_id = cursor.lastrowid
        await invalidate_profiles_after_commit(conn)
    res = await get_voice_profile(conn, new_id)
    if res is None:
        raise RuntimeError(f"Failed to retrieve created voice profile {new_id}")
    return res


async def find_deleted_profile_id(conn: aiosqlite.Connection, name: str) -> int | None:
    """The id the latest deleted character of this name had, unless something else has it now."""
    row = await (await conn.execute(
        "SELECT MAX(profile_id) FROM deleted_profiles WHERE name = ? AND profile_id NOT IN (SELECT id FROM voice_profiles);",
        (name,),
    )).fetchone()
    return row[0] if row else None


async def reclaim_deleted_profile(conn: aiosqlite.Connection, profile_id: int) -> None:
    """Gives a character that is back under its old id the chats it had, except those moved to another one."""
    await conn.execute(
        "UPDATE sessions SET voice_profile_id = ?1, settings_json = "
        "CASE WHEN json_valid(settings_json) THEN json_set(settings_json, '$.voiceProfileId', ?1) ELSE settings_json END "
        "WHERE voice_profile_id IS NULL AND id IN "
        "(SELECT value FROM deleted_profiles, json_each(session_ids) WHERE profile_id = ?1);",
        (profile_id,),
    )
    await conn.execute(
        "UPDATE voice_profiles SET player_role = COALESCE((SELECT player_role FROM deleted_profiles WHERE profile_id = ?1), '') "
        "WHERE id = ?1 AND player_role = '';",
        (profile_id,),
    )
    await conn.execute(
        "UPDATE voice_profiles SET voice_lang = COALESCE((SELECT voice_lang FROM deleted_profiles WHERE profile_id = ?1), voice_lang) "
        "WHERE id = ?1;",
        (profile_id,),
    )
    await conn.execute("DELETE FROM deleted_profiles WHERE profile_id = ?;", (profile_id,))


async def update_voice_profile(conn: aiosqlite.Connection, profile_id: int, updates: VoiceProfileUpdate) -> VoiceProfileResponse | None:
    """Updates fields of an existing voice profile."""
    current = await get_voice_profile(conn, profile_id)
    if not current:
        return None

    fields = []
    values: list[Any] = []
    up_dict = updates.model_dump(exclude_unset=True)
    if up_dict.keys() - _UPDATE_COLUMNS:
        raise ValueError("Unsupported voice profile update columns")

    for k, v in up_dict.items():
        if k == "is_default":
            fields.append("is_default = ?")
            values.append(1 if v else 0)
        else:
            fields.append(f"{k} = ?")
            values.append(v)

    if fields:
        fields.append("updated_at = CURRENT_TIMESTAMP")
        values.append(profile_id)
        query = f"UPDATE voice_profiles SET {', '.join(fields)} WHERE id = ?;"
        async with immediate_transaction(conn):
            if up_dict.get("is_default"):
                await conn.execute("UPDATE voice_profiles SET is_default = 0 WHERE id != ?;", (profile_id,))
            await conn.execute(query, tuple(values))
            await invalidate_profiles_after_commit(conn)

    return await get_voice_profile(conn, profile_id)


async def set_active_voice_profile(conn: aiosqlite.Connection, profile_id: int) -> bool:
    """Sets the active voice profile ID in the settings table."""
    try:
        async with immediate_transaction(conn):
            cursor = await conn.execute(
                "UPDATE settings SET active_voice_profile_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1;",
                (profile_id,),
            )
            if not cursor.rowcount:
                return False
            await invalidate_profiles_after_commit(conn)
        return True
    except Exception:
        try:
            async with immediate_transaction(conn):
                cursor = await conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('active_voice_profile_id', ?);",
                    (str(profile_id),),
                )
                if not cursor.rowcount:
                    return False
                await invalidate_profiles_after_commit(conn)
            return True
        except Exception:
            return False


def _matches_profile_id(raw: Any, profile_id: int) -> bool:
    """Checks whether a JSON voiceProfileId value refers to profile_id."""
    if isinstance(raw, bool):
        return False
    if isinstance(raw, int):
        return raw == profile_id
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip()) == profile_id
    return False


async def delete_voice_profile(conn: aiosqlite.Connection, profile_id: int) -> bool:
    """Deletes a voice profile record and atomically unbinds sessions and active settings.

    Unbinding leaves each session's updated_at alone, so deleting a voice does not
    move its old chats to the top of the recents. The name and the chats are noted, so that the
    character finds its memories, diary and chats when it is imported again.
    """
    async with immediate_transaction(conn):
        await conn.execute(
            "INSERT OR REPLACE INTO deleted_profiles (profile_id, name, player_role, voice_lang, session_ids) SELECT id, name, player_role, voice_lang, "
            "(SELECT json_group_array(s.id) FROM sessions s WHERE s.voice_profile_id = v.id) FROM voice_profiles v WHERE id = ?;",
            (profile_id,),
        )
        cursor = await conn.execute("DELETE FROM voice_profiles WHERE id = ?;", (profile_id,))
        if not cursor.rowcount:
            return False

        await conn.execute(
            "UPDATE sessions SET voice_profile_id = NULL WHERE voice_profile_id = ?;",
            (profile_id,),
        )

        try:
            rows = await (
                await conn.execute(
                    "SELECT id, settings_json FROM sessions WHERE settings_json IS NOT NULL AND settings_json != '';"
                )
            ).fetchall()
        except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
            if "no such column" not in str(exc).lower():
                raise
            rows = []

        for sess_id, raw_json in rows:
            if not isinstance(raw_json, str):
                continue
            try:
                data = json.loads(raw_json)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(data, dict) and _matches_profile_id(data.get("voiceProfileId"), profile_id):
                data["voiceProfileId"] = None
                # The outfit was the deleted character's; the page clears its copy too.
                if "advOutfit" in data:
                    data["advOutfit"] = ""
                await conn.execute(
                    "UPDATE sessions SET settings_json = ? WHERE id = ?;",
                    (json.dumps(data, ensure_ascii=False), sess_id),
                )

        await conn.execute(
            "UPDATE settings SET active_voice_profile_id = NULL, updated_at = CURRENT_TIMESTAMP WHERE active_voice_profile_id = ?;",
            (profile_id,),
        )
        await invalidate_profiles_after_commit(conn)
    return True
