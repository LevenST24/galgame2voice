"""Consistent, portable text backups independent of sidebar/history pagination."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from typing import Any, Sequence

import aiosqlite

from galgame2voice.database.crud_modules.memory_affection import calculate_affection_level
from galgame2voice.database.crud_modules.sessions import CHARACTER_NAME_HINT
from galgame2voice.database.models import decode_lines
from galgame2voice.database.session import get_db
from galgame2voice.services.character_identity import UNBOUND_CHARACTER_ID
from galgame2voice.services.chat_backup_validation import (
    _COMPANION_WRAPPER_OVERHEAD,
    _MAX_EMOTION_LEN,
    _clean_text,
    _format_utc_sqlite_timestamp,
    _merge_unlocked_dialogues,
    _parse_datetime,
    _parse_timestamp_ms,
    _parse_unlocked_dialogues,
    _sanitize_unlocked_dialogues,
    _timestamp,
    _too_large,
    _valid_adv_setting,
    build_profile_lookup,
    import_timestamp,
    is_valid_outfit_id,
    parse_affection_entry,
    parse_memory_entry,
    resolve_companion_character_id,
    validate_adv_settings,
    validate_companion_payload_bounds as _validate_companion_payload_bounds,
)

__all__ = [
    "MAX_SESSIONS",
    "MAX_MESSAGES",
    "MAX_TEXT",
    "MAX_COMPANION_MEMORIES",
    "MAX_COMPANION_AFFECTION",
    "MAX_COMPANION_TEXT",
    "SESSION_SETTINGS",
    "is_valid_outfit_id",
    "_valid_adv_setting",
    "validate_adv_settings",
    "_parse_datetime",
    "_parse_timestamp_ms",
    "_format_utc_sqlite_timestamp",
    "_timestamp",
    "import_timestamp",
    "_too_large",
    "_clean_text",
    "_sanitize_unlocked_dialogues",
    "_parse_unlocked_dialogues",
    "_merge_unlocked_dialogues",
    "validate_companion_payload_bounds",
    "_export_companion_snapshot",
    "restore_companion_backup",
    "export_chat_backup",
]

MAX_SESSIONS = 10000
MAX_MESSAGES = 50000
MAX_TEXT = 10_000_000
MAX_COMPANION_MEMORIES = 5000
MAX_COMPANION_AFFECTION = 500
MAX_COMPANION_TEXT = 4_000_000

SESSION_SETTINGS = frozenset({
    "systemPrompt", "voiceProfileId", "temperature", "topP", "maxTokens",
    "freqPenalty", "presPenalty", "maxContext", "aiAdaptiveVoice", "ttsSpeed",
    "ttsTopK", "ttsTopP", "ttsTemperature",
    "advPlayerName", "advPrimaryLanguage", "advSubtitleLanguage",
    "advWindowOpacity", "advTextIntervalMs", "advInterruptVoice", "advAutoBaseMs",
    "advAutoPerCharMs", "advAutoMode", "advOutfit", "advBlink", "advLipSync",
    "advBackground", "advBgTime",
})


def validate_companion_payload_bounds(companion: dict[str, Any] | None) -> int:
    """Validates companion backup payload size/count bounds using active limits."""
    return _validate_companion_payload_bounds(companion, max_memories=MAX_COMPANION_MEMORIES, max_affection=MAX_COMPANION_AFFECTION, max_text=MAX_COMPANION_TEXT)


async def _export_companion_snapshot(
    conn: aiosqlite.Connection,
    *,
    messages_size: int,
) -> dict[str, Any]:
    """Exports bounded companion memories and affection, degrading gracefully instead of blocking chat export."""
    remaining_text = max(0, MAX_TEXT - messages_size)
    budget = min(MAX_COMPANION_TEXT, remaining_text)
    entry_budget = max(0, budget - _COMPANION_WRAPPER_OVERHEAD)
    entries_size = 0
    truncated = False

    memories: list[dict[str, Any]] = []
    async with conn.execute(
        "SELECT m.user_id, m.character_id, vp.name AS character_name, "
        "m.category, m.fact_key, m.fact_value, m.confidence, "
        "m.fulfilled_at, m.updated_at "
        "FROM user_memories m "
        "LEFT JOIN voice_profiles vp ON vp.id = m.character_id AND m.character_id > 0 "
        "WHERE m.character_id IS NULL OR m.character_id <= 0 "
        "OR (vp.id IS NOT NULL AND TRIM(vp.name) != '') "
        "ORDER BY m.updated_at DESC, m.id DESC LIMIT ?",
        (MAX_COMPANION_MEMORIES + 1,),
    ) as cursor:
        mem_rows = list(await cursor.fetchall())
    if len(mem_rows) > MAX_COMPANION_MEMORIES:
        truncated = True
        mem_rows = mem_rows[:MAX_COMPANION_MEMORIES]

    for row in mem_rows:
        raw_char_id = row["character_id"]
        is_unbound = raw_char_id is None or int(raw_char_id) <= 0
        char_name = None if is_unbound else str(row["character_name"]).strip()
        try:
            conf = float(row["confidence"]) if row["confidence"] is not None else 1.0
        except (TypeError, ValueError):
            conf = 1.0
        if not math.isfinite(conf):
            conf = 1.0
        conf = max(0.0, min(1.0, conf))
        fulfilled_raw = row["fulfilled_at"]
        updated_raw = row["updated_at"]
        mem_entry: dict[str, Any] = {
            "user_id": str(row["user_id"] or "default_user"),
            "character_name": char_name,
            "category": str(row["category"] or "preference"),
            "fact_key": str(row["fact_key"] or ""),
            "fact_value": str(row["fact_value"] or ""),
            "confidence": conf,
            "fulfilled_at": str(fulfilled_raw) if fulfilled_raw else None,
            "updated_at": str(updated_raw) if updated_raw else None,
        }
        entry_cost = len(json.dumps(mem_entry, ensure_ascii=False)) + (2 if memories else 0)
        if entries_size + entry_cost > entry_budget:
            truncated = True
            break
        entries_size += entry_cost
        memories.append(mem_entry)

    affection: list[dict[str, Any]] = []
    async with conn.execute(
        "SELECT a.user_id, a.character_id, vp.name AS character_name, "
        "a.affection_score, a.affection_level, a.current_emotion, "
        "a.interaction_count, a.last_interaction_date, a.unlocked_dialogues, "
        "a.custom_nickname, a.updated_at "
        "FROM character_affection a "
        "JOIN voice_profiles vp ON vp.id = a.character_id AND a.character_id > 0 "
        "WHERE TRIM(vp.name) != '' "
        "ORDER BY a.updated_at DESC, a.id DESC LIMIT ?",
        (MAX_COMPANION_AFFECTION + 1,),
    ) as cursor:
        aff_rows = list(await cursor.fetchall())
    if len(aff_rows) > MAX_COMPANION_AFFECTION:
        truncated = True
        aff_rows = aff_rows[:MAX_COMPANION_AFFECTION]

    for row in aff_rows:
        score = max(0, min(100, int(row["affection_score"] or 0)))
        level, _ = calculate_affection_level(score)
        interaction_count = max(0, int(row["interaction_count"] or 0))
        raw_nick = row["custom_nickname"]
        custom_nickname = raw_nick.strip() if isinstance(raw_nick, str) and raw_nick.strip() else None
        last_date = str(row["last_interaction_date"] or "").strip()
        updated_str = str(row["updated_at"] or "").strip()
        if last_date:
            last_interaction: str | None = (
                updated_str if updated_str.startswith(last_date) else last_date
            )
        elif interaction_count > 0 and updated_str:
            last_interaction = updated_str
        else:
            last_interaction = None
        unlocked_dialogues = _parse_unlocked_dialogues(row["unlocked_dialogues"])
        current_emotion = _clean_text(row["current_emotion"], _MAX_EMOTION_LEN) or "normal"
        aff_entry: dict[str, Any] = {
            "user_id": str(row["user_id"] or "default_user"),
            "character_name": str(row["character_name"]).strip(),
            "score": score,
            "level": level,
            "interaction_count": interaction_count,
            "custom_nickname": custom_nickname,
            "last_interaction": last_interaction,
            "current_emotion": current_emotion,
            "unlocked_dialogues": unlocked_dialogues,
        }
        entry_cost = len(json.dumps(aff_entry, ensure_ascii=False)) + (2 if affection else 0)
        if entries_size + entry_cost > entry_budget:
            truncated = True
            break
        entries_size += entry_cost
        affection.append(aff_entry)

    companion: dict[str, Any] = {
        "version": 1,
        "memories": memories,
        "affection": affection,
    }
    if truncated:
        companion["truncated"] = True
    return companion


async def restore_companion_backup(
    conn: aiosqlite.Connection,
    companion: dict[str, Any] | None,
    *,
    profile_rows: Sequence[Any] | None = None,
) -> dict[str, int]:
    """Restores portable companion memories and affection into an active DB transaction.

    Resolves characters by exact trimmed profile name, then normalized ``identity_key``,
    then character pack alias fallback. Missing or ambiguous characters and malformed
    entries are skipped safely without aborting the surrounding backup import.
    """
    empty_result = {
        "restored_memories": 0,
        "skipped_memories": 0,
        "restored_affection": 0,
        "skipped_affection": 0,
    }
    if companion is None or not isinstance(companion, dict):
        return empty_result

    raw_version = companion.get("version")
    if raw_version is not None and (isinstance(raw_version, bool) or raw_version != 1):
        return empty_result

    conn.row_factory = aiosqlite.Row
    if profile_rows is None:
        rows = list(await (await conn.execute("SELECT id, name FROM voice_profiles")).fetchall())
    else:
        rows = list(profile_rows)

    exact_by_name, key_by_name = build_profile_lookup(rows)

    restored_memory_keys: set[tuple[str, int, str]] = set()
    restored_nicknames: dict[tuple[str, int], str] = {}
    skipped_memories = 0
    raw_memories = companion.get("memories")
    if isinstance(raw_memories, list):
        for entry in raw_memories[:MAX_COMPANION_MEMORIES]:
            parsed_mem = parse_memory_entry(entry)
            if parsed_mem is None:
                skipped_memories += 1
                continue

            raw_char = parsed_mem["character_name"]
            if raw_char is None:
                character_id = UNBOUND_CHARACTER_ID
            else:
                resolved_id = await resolve_companion_character_id(
                    raw_char, rows, exact_by_name, key_by_name
                )
                if resolved_id is None or resolved_id <= 0:
                    skipped_memories += 1
                    continue
                character_id = resolved_id

            user_id = parsed_mem["user_id"]
            category = parsed_mem["category"]
            fact_key = parsed_mem["fact_key"]
            fact_value = parsed_mem["fact_value"]
            confidence = parsed_mem["confidence"]
            fulfilled_at = parsed_mem["fulfilled_at"]
            updated_at = parsed_mem["updated_at"]
            imported_ms = parsed_mem["imported_ms"]

            existing_mem = await (
                await conn.execute(
                    "SELECT id, updated_at FROM user_memories "
                    "WHERE user_id = ? AND character_id = ? AND fact_key = ?",
                    (user_id, character_id, fact_key),
                )
            ).fetchone()
            if existing_mem is None:
                if updated_at is not None:
                    await conn.execute(
                        "INSERT INTO user_memories ("
                        "user_id, character_id, category, fact_key, fact_value, "
                        "confidence, fulfilled_at, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            user_id, character_id, category, fact_key, fact_value,
                            confidence, fulfilled_at, updated_at, updated_at,
                        ),
                    )
                else:
                    await conn.execute(
                        "INSERT INTO user_memories ("
                        "user_id, character_id, category, fact_key, fact_value, "
                        "confidence, fulfilled_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            user_id, character_id, category, fact_key, fact_value,
                            confidence, fulfilled_at,
                        ),
                    )
                restored_memory_keys.add((user_id, character_id, fact_key))
                if fact_key == "nickname":
                    restored_nicknames[(user_id, character_id)] = fact_value
            else:
                existing_ms = _parse_timestamp_ms(existing_mem["updated_at"])
                if imported_ms is not None and (existing_ms is None or imported_ms > existing_ms):
                    await conn.execute(
                        "UPDATE user_memories "
                        "SET category = ?, fact_value = ?, confidence = ?, "
                        "fulfilled_at = ?, updated_at = ? "
                        "WHERE id = ?",
                        (category, fact_value, confidence, fulfilled_at, updated_at, existing_mem["id"]),
                    )
                    restored_memory_keys.add((user_id, character_id, fact_key))
                    if fact_key == "nickname":
                        restored_nicknames[(user_id, character_id)] = fact_value
                else:
                    skipped_memories += 1

    restored_affection_keys: set[tuple[str, int]] = set()
    skipped_affection = 0
    raw_affection = companion.get("affection")
    if isinstance(raw_affection, list):
        for entry in raw_affection[:MAX_COMPANION_AFFECTION]:
            parsed_aff = parse_affection_entry(entry)
            if parsed_aff is None:
                skipped_affection += 1
                continue

            resolved_id = await resolve_companion_character_id(
                parsed_aff["character_name"], rows, exact_by_name, key_by_name
            )
            if resolved_id is None or resolved_id <= 0:
                skipped_affection += 1
                continue
            character_id = resolved_id

            user_id = parsed_aff["user_id"]
            score = parsed_aff["score"]
            level = parsed_aff["level"]
            interaction_count = parsed_aff["interaction_count"]
            custom_nickname = parsed_aff["custom_nickname"]
            last_interaction_date = parsed_aff["last_interaction_date"]
            aff_updated_at = parsed_aff["aff_updated_at"]
            imported_emotion = parsed_aff["imported_emotion"]
            imported_unlocked = parsed_aff["imported_unlocked"]

            existing_aff = await (
                await conn.execute(
                    "SELECT id, affection_score, interaction_count, current_emotion, "
                    "last_interaction_date, unlocked_dialogues, custom_nickname "
                    "FROM character_affection "
                    "WHERE user_id = ? AND character_id = ?",
                    (user_id, character_id),
                )
            ).fetchone()
            if existing_aff is None:
                await conn.execute(
                    "INSERT INTO character_affection ("
                    "user_id, character_id, affection_score, affection_level, current_emotion, "
                    "interaction_count, daily_points_earned, last_interaction_date, "
                    "unlocked_dialogues, custom_nickname, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))",
                    (
                        user_id,
                        character_id,
                        score,
                        level,
                        imported_emotion or "normal",
                        interaction_count,
                        last_interaction_date,
                        json.dumps(imported_unlocked, ensure_ascii=False),
                        custom_nickname,
                        aff_updated_at,
                    ),
                )
                restored_affection_keys.add((user_id, character_id))
            else:
                existing_ic = int(existing_aff["interaction_count"] or 0)
                existing_score = int(existing_aff["affection_score"] or 0)
                existing_unlocked = _parse_unlocked_dialogues(existing_aff["unlocked_dialogues"])
                merged_unlocked = _merge_unlocked_dialogues(existing_unlocked, imported_unlocked)
                synced_nickname = restored_nicknames.get((user_id, character_id))
                should_update = (
                    interaction_count > existing_ic
                    or (interaction_count == existing_ic and score > existing_score)
                )
                if should_update:
                    merged_nick = (
                        custom_nickname
                        if custom_nickname is not None
                        else (synced_nickname if synced_nickname is not None else existing_aff["custom_nickname"])
                    )
                    merged_emotion = imported_emotion or str(existing_aff["current_emotion"] or "normal")
                    merged_date = last_interaction_date or str(existing_aff["last_interaction_date"] or "")
                    await conn.execute(
                        "UPDATE character_affection "
                        "SET affection_score = ?, affection_level = ?, current_emotion = ?, "
                        "interaction_count = ?, last_interaction_date = ?, "
                        "unlocked_dialogues = ?, custom_nickname = ?, "
                        "updated_at = COALESCE(?, CURRENT_TIMESTAMP) "
                        "WHERE id = ?",
                        (
                            score,
                            level,
                            merged_emotion,
                            interaction_count,
                            merged_date,
                            json.dumps(merged_unlocked, ensure_ascii=False),
                            merged_nick,
                            aff_updated_at,
                            existing_aff["id"],
                        ),
                    )
                    restored_affection_keys.add((user_id, character_id))
                elif merged_unlocked != existing_unlocked or (
                    synced_nickname is not None and synced_nickname != existing_aff["custom_nickname"]
                ):
                    merged_nick = synced_nickname if synced_nickname is not None else existing_aff["custom_nickname"]
                    await conn.execute(
                        "UPDATE character_affection "
                        "SET unlocked_dialogues = ?, custom_nickname = ? "
                        "WHERE id = ?",
                        (
                            json.dumps(merged_unlocked, ensure_ascii=False),
                            merged_nick,
                            existing_aff["id"],
                        ),
                    )
                    restored_affection_keys.add((user_id, character_id))
                else:
                    skipped_affection += 1

    for (nick_uid, nick_pid), nick_val in restored_nicknames.items():
        if (nick_uid, nick_pid) in restored_affection_keys:
            continue
        existing_row = await (
            await conn.execute(
                "SELECT id, custom_nickname FROM character_affection WHERE user_id = ? AND character_id = ?",
                (nick_uid, nick_pid),
            )
        ).fetchone()
        if existing_row is not None and existing_row["custom_nickname"] != nick_val:
            await conn.execute(
                "UPDATE character_affection SET custom_nickname = ? WHERE id = ?",
                (nick_val, existing_row["id"]),
            )

    return {
        "restored_memories": len(restored_memory_keys),
        "skipped_memories": skipped_memories,
        "restored_affection": len(restored_affection_keys),
        "skipped_affection": skipped_affection,
    }


async def export_chat_backup() -> dict[str, Any]:
    async with get_db() as conn:
        # A read transaction provides one WAL snapshot without reserving a writer.
        await conn.execute("BEGIN")
        try:
            async with conn.execute(
                "SELECT s.*, vp.name AS character_name "
                "FROM sessions s "
                "LEFT JOIN voice_profiles vp ON vp.id = s.voice_profile_id "
                "ORDER BY s.updated_at DESC, s.id DESC LIMIT ?",
                (MAX_SESSIONS + 1,),
            ) as cursor:
                rows = list(await cursor.fetchall())
            if len(rows) > MAX_SESSIONS:
                raise _too_large()
            sessions: dict[str, dict[str, Any]] = {}
            for row in rows:
                try:
                    settings = json.loads(row["settings_json"] or "{}")
                except (TypeError, ValueError):
                    settings = {}
                hint = settings.get(CHARACTER_NAME_HINT) if isinstance(settings, dict) else None
                settings = {key: value for key, value in settings.items() if key in SESSION_SETTINGS} if isinstance(settings, dict) else {}
                settings = validate_adv_settings(settings)
                settings["voiceProfileId"] = row["voice_profile_id"]
                if row["custom_system_prompt"]:
                    settings["systemPrompt"] = row["custom_system_prompt"]
                # A session imported before its character was installed keeps the backup's name.
                character_name = (row["character_name"] or (hint if isinstance(hint, str) else "")).strip()
                session_entry: dict[str, Any] = {
                    "id": row["id"], "title": row["title"] or "新对话", "settings": settings,
                    "createdAt": _timestamp(row["created_at"]), "updatedAt": _timestamp(row["updated_at"]),
                    "messages": [],
                }
                if character_name:
                    session_entry["characterName"] = character_name
                sessions[row["id"]] = session_entry
            count = size = 0
            async with conn.execute(
                "SELECT m.id, m.session_id, m.role, m.content_chinese, m.content_japanese, m.created_at, m.lines_json "
                "FROM messages m JOIN sessions s ON s.id = m.session_id ORDER BY m.id LIMIT ?", (MAX_MESSAGES + 1,)
            ) as cursor:
                async for row in cursor:
                    count += 1
                    content, japanese = row["content_chinese"] or "", row["content_japanese"] or ""
                    if count > MAX_MESSAGES:
                        raise _too_large()
                    messages = sessions[row["session_id"]]["messages"]
                    if len(messages) >= 10000:
                        raise _too_large()
                    raw_lines = decode_lines(row["lines_json"])
                    if raw_lines is not None:
                        lines: list[dict[str, Any]] | None = [
                            {
                                "index": line["index"],
                                "zh": line["zh"],
                                "ja": line["ja"],
                                "emotion": line["emotion"],
                                "act": line["act"],
                                "audio": {"status": "skipped", "chunks": []},
                            }
                            for line in raw_lines
                        ]
                    else:
                        lines = None
                    # Measure what the file carries, the same way import does: the stored audio
                    # chunks are dropped above, so they must not count toward the limit.
                    size += len(content) + len(japanese)
                    if lines is not None:
                        size += len(json.dumps(lines, ensure_ascii=False))
                    if size > MAX_TEXT:
                        raise _too_large()
                    messages.append({
                        "id": f"m_{row['id']}", "role": row["role"], "content": content,
                        "japanese": japanese, "ts": _timestamp(row["created_at"]),
                        "lines": lines,
                    })
            companion = await _export_companion_snapshot(conn, messages_size=size)
            return {
                "format": "galgame2voice.chat", "version": 1,
                "exportedAt": datetime.now(timezone.utc).isoformat(),
                "sessions": list(sessions.values()), "activeId": next(iter(sessions), None), "global": {},
                "companion": companion,
            }
        finally:
            await conn.rollback()
