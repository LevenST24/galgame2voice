"""Consistent, portable text backups independent of sidebar/history pagination."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import math
from typing import Any, Sequence
import unicodedata

import aiosqlite
from fastapi import HTTPException

from galgame2voice.database.crud_modules.memory_affection import calculate_affection_level
from galgame2voice.database.crud_modules.sessions import CHARACTER_NAME_HINT
from galgame2voice.database.models import decode_lines
from galgame2voice.database.session import get_db
from galgame2voice.services.background_manifest import BACKGROUND_ID_RE
from galgame2voice.services.builtin_characters import get_builtin_character_by_query
from galgame2voice.services.character_identity import (
    UNBOUND_CHARACTER_ID,
    AmbiguousProfileName,
    identity_key,
    resolve_profile_for_query,
)
from galgame2voice.services.chat_pipelines.story_opening import MAX_OPENING_CHARS
from galgame2voice.services.diary import MAX_BACKUP_ENTRIES, list_backup_entries, restore_backup_entry
from galgame2voice.services.saved_lines import list_star_marks

MAX_SESSIONS = 10000
MAX_MESSAGES = 50000
MAX_TEXT = 10_000_000
MAX_COMPANION_MEMORIES = 5000
MAX_COMPANION_AFFECTION = 500
MAX_COMPANION_TEXT = 4_000_000

_MAX_USER_ID_LEN = 128
_MAX_CHARACTER_NAME_LEN = 200
_MAX_MEMORY_FIELD_LEN = 200
_MAX_CUSTOM_NICKNAME_LEN = 64
_MAX_TIMESTAMP_LEN = 64
_MAX_EMOTION_LEN = 64
_MAX_UNLOCKED_DIALOGUES = 500
_MAX_DIALOGUE_ID_LEN = 128
_MAX_INTERACTION_COUNT = 1_000_000_000
# Wrapper margin for {"version": 1, "memories": [], "affection": [], "truncated": true}
# so a truncated companion export stays within both MAX_COMPANION_TEXT and MAX_TEXT on re-import.
_COMPANION_WRAPPER_OVERHEAD = 80

SESSION_SETTINGS = frozenset({
    "systemPrompt", "voiceProfileId", "temperature", "topP", "maxTokens",
    "freqPenalty", "presPenalty", "maxContext", "aiAdaptiveVoice", "ttsSpeed",
    "ttsTopK", "ttsTopP", "ttsTemperature",
    "advPlayerName", "advPrimaryLanguage", "advSubtitleLanguage",
    "advWindowOpacity", "advTextIntervalMs", "advInterruptVoice", "advAutoBaseMs",
    "advAutoPerCharMs", "advAutoMode", "advReplyLength", "advNarration", "advOfferIdeas", "advIdleOpening", "advOpening",
    "advOutfit", "advBlink", "advLipSync",
    "advBackground", "advBgTime", "advWeather",
})

_ADV_ENUMS = {
    "advPrimaryLanguage": {"zh", "ja"}, "advSubtitleLanguage": {"zh", "ja", "none"},
    "advAutoMode": {"normal", "voice-priority"},
    "advReplyLength": {"auto", "short", "medium", "long"},
    "advIdleOpening": {"off", "2", "5", "10"},
    "advBgTime": {"auto", "day", "evening", "night"},
    "advWeather": {"none", "rain", "snow", "petals", "fireflies"},
}
_ADV_RANGES = {"advWindowOpacity": 100, "advTextIntervalMs": 100, "advAutoBaseMs": 6000, "advAutoPerCharMs": 200}
# ECMAScript trim (pickSettings), which differs from Python str.strip for BOM/NEL.
# The browser enforces the 40-grapheme player-name limit with Intl.Segmenter.
# The server only bounds the length, so it never drops a name the browser accepts.
_PLAYER_NAME_MAX_CODEPOINTS = 400
_JS_WHITESPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def is_valid_outfit_id(value: object) -> bool:
    """Manifest keys, never paths: the same rule the portrait loader and the frontend use."""
    if not isinstance(value, str):
        return False
    if value == "":
        return True
    return (
        bool(value.strip(_JS_WHITESPACE))
        and value != "."
        and len(value) <= 200
        and ".." not in value
        and not any(char in "/\\" or unicodedata.category(char) == "Cc" for char in value)
    )


def _valid_adv_setting(key: str, value: Any) -> bool:
    if key in {"advInterruptVoice", "advNarration", "advOfferIdeas", "advBlink", "advLipSync"}:
        return type(value) is bool
    if key in _ADV_ENUMS:
        return isinstance(value, str) and value in _ADV_ENUMS[key]
    if key in _ADV_RANGES:
        # JSON numbers have one type in JS: 75.0 is an integer there, true is not.
        return type(value) in {int, float} and 0 <= value <= _ADV_RANGES[key] and math.isfinite(value) and int(value) == value
    if key == "advPlayerName":
        return isinstance(value, str) and bool(value.strip(_JS_WHITESPACE)) and len(value) <= _PLAYER_NAME_MAX_CODEPOINTS
    if key == "advOpening":
        return isinstance(value, str) and len(value) <= MAX_OPENING_CHARS
    if key == "advOutfit":
        return is_valid_outfit_id(value)
    if key == "advBackground":
        # "" (follow the character's work), "none" (plain sky) or a global "<work>/<id>" key.
        if not isinstance(value, str):
            return False
        if value in ("", "none"):
            return True
        parts = value.split("/")
        return len(parts) == 2 and all(BACKGROUND_ID_RE.fullmatch(part) for part in parts)
    return True


def validate_adv_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Drop invalid P3 values, preserving every unrelated key for the caller."""
    result = {
        key: value
        for key, value in settings.items()
        if key not in {"advEnabled", "advReplyFormat"} and _valid_adv_setting(key, value)
    }
    primary = result.get("advPrimaryLanguage", "zh")
    if result.get("advSubtitleLanguage", "ja") == primary:
        result.pop("advSubtitleLanguage", None)
    return result


def _parse_datetime(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > _MAX_TIMESTAMP_LEN or "\x00" in cleaned:
        return None
    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, OverflowError, OSError):
        return None


def _parse_timestamp_ms(value: str | None) -> int | None:
    dt = _parse_datetime(value)
    if dt is None:
        return None
    try:
        return int(dt.timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def _format_utc_sqlite_timestamp(dt: datetime) -> str:
    """Formats a parsed datetime to canonical UTC SQLite TIMESTAMP order."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _timestamp(value: str | None) -> int:
    parsed = _parse_timestamp_ms(value)
    return parsed if parsed is not None else 0


def import_timestamp(value: int | None) -> str:
    dt = datetime.now(timezone.utc) if value is None else datetime.fromtimestamp(value / 1000, timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _too_large() -> HTTPException:
    return HTTPException(413, "记录超过单份聊天备份的导入上限，请关闭程序后备份整个 data 文件夹；当前记录未修改。")


def _clean_text(value: Any, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or "\x00" in cleaned:
        return None
    return cleaned


def _sanitize_unlocked_dialogues(items: Sequence[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = _clean_text(item, _MAX_DIALOGUE_ID_LEN)
        if cleaned and cleaned not in seen:
            result.append(cleaned)
            seen.add(cleaned)
            if len(result) >= _MAX_UNLOCKED_DIALOGUES:
                break
    return result


def _parse_unlocked_dialogues(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return _sanitize_unlocked_dialogues(raw)
    if not isinstance(raw, str) or not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return _sanitize_unlocked_dialogues(parsed)


def _merge_unlocked_dialogues(existing: list[str], incoming: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in (*existing, *incoming):
        if item and item not in seen:
            merged.append(item)
            seen.add(item)
            if len(merged) >= _MAX_UNLOCKED_DIALOGUES:
                break
    return merged


def validate_companion_payload_bounds(companion: dict[str, Any] | None) -> int:
    """Validates companion backup payload size/count bounds and returns serialized length."""
    if companion is None:
        return 0
    memories = companion.get("memories")
    if isinstance(memories, list) and len(memories) > MAX_COMPANION_MEMORIES:
        raise ValueError("备份中的记忆数量超过上限，请拆分后导入，当前记录未修改。")
    affection = companion.get("affection")
    if isinstance(affection, list) and len(affection) > MAX_COMPANION_AFFECTION:
        raise ValueError("备份中的好感记录数量超过上限，请拆分后导入，当前记录未修改。")
    try:
        encoded = json.dumps(companion, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("备份中的记忆与好感数据格式无效，当前记录未修改。") from exc
    if len(encoded) > MAX_COMPANION_TEXT:
        raise ValueError("备份中的记忆与好感数据过大，请拆分后导入，当前记录未修改。")
    if not memories and not affection and not companion.get("diary") and len(encoded) <= _COMPANION_WRAPPER_OVERHEAD:
        return 0
    return len(encoded)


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

    diary: list[dict[str, str]] = []
    for diary_entry in await list_backup_entries(conn):
        entry_cost = len(json.dumps(diary_entry, ensure_ascii=False)) + 2
        if entries_size + entry_cost > entry_budget:
            truncated = True
            break
        entries_size += entry_cost
        diary.append(diary_entry)

    companion: dict[str, Any] = {
        "version": 1,
        "memories": memories,
        "affection": affection,
    }
    if diary:
        companion["diary"] = diary
    if truncated:
        companion["truncated"] = True
    return companion


async def restore_companion_backup(
    conn: aiosqlite.Connection,
    companion: dict[str, Any] | None,
    *,
    profile_rows: Sequence[Any] | None = None,
) -> dict[str, int]:
    """Restores portable companion memories, affection and diaries into an active DB transaction.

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
        rows = list(await (await conn.execute("SELECT * FROM voice_profiles")).fetchall())
    else:
        rows = list(profile_rows)

    exact_by_name: dict[str, int | None] = {}
    key_by_name: dict[str, int | None] = {}
    by_package_id: dict[str, int] = {}
    for row in rows:
        raw_name = str(row["name"] or "").strip()
        pid = int(row["id"])
        if raw_name:
            exact_by_name[raw_name] = None if raw_name in exact_by_name else pid
        key = identity_key(raw_name)
        if key:
            key_by_name[key] = None if key in key_by_name else pid
        pkg_id = row["package_id"] if "package_id" in row.keys() else None
        if pkg_id:
            by_package_id[identity_key(str(pkg_id))] = pid

    async def _resolve_char_id(character_name: str) -> int | None:
        cleaned = character_name.strip()
        if not cleaned or len(cleaned) > _MAX_CHARACTER_NAME_LEN or "\x00" in cleaned:
            return None
        if cleaned in exact_by_name:
            return exact_by_name[cleaned]
        key = identity_key(cleaned)
        if not key or key == "default":
            return None
        if key in key_by_name:
            return key_by_name[key]
        builtin_spec = get_builtin_character_by_query(cleaned)
        if builtin_spec is not None:
            builtin_pid = by_package_id.get(identity_key(builtin_spec.id))
            if builtin_pid is not None:
                key_by_name[key] = builtin_pid
                return builtin_pid
        try:
            profile, _, _ = await asyncio.to_thread(resolve_profile_for_query, rows, cleaned)
        except AmbiguousProfileName:
            key_by_name[key] = None
            return None
        resolved = int(profile["id"]) if profile is not None else None
        key_by_name[key] = resolved
        return resolved

    restored_memory_keys: set[tuple[str, int, str]] = set()
    restored_nicknames: dict[tuple[str, int], str] = {}
    skipped_memories = 0
    raw_memories = companion.get("memories")
    if isinstance(raw_memories, list):
        for entry in raw_memories[:MAX_COMPANION_MEMORIES]:
            if not isinstance(entry, dict):
                skipped_memories += 1
                continue

            raw_uid = entry.get("user_id")
            if raw_uid is None:
                user_id = "default_user"
            else:
                uid_clean = _clean_text(raw_uid, _MAX_USER_ID_LEN)
                if uid_clean is None:
                    skipped_memories += 1
                    continue
                user_id = uid_clean

            raw_char = entry.get("character_name")
            if raw_char is None:
                character_id = UNBOUND_CHARACTER_ID
            elif isinstance(raw_char, str):
                resolved_id = await _resolve_char_id(raw_char)
                if resolved_id is None or resolved_id <= 0:
                    skipped_memories += 1
                    continue
                character_id = resolved_id
            else:
                skipped_memories += 1
                continue

            category = _clean_text(entry.get("category"), _MAX_MEMORY_FIELD_LEN)
            fact_key = _clean_text(entry.get("fact_key"), _MAX_MEMORY_FIELD_LEN)
            fact_value = _clean_text(entry.get("fact_value"), _MAX_MEMORY_FIELD_LEN)
            if category is None or fact_key is None or fact_value is None:
                skipped_memories += 1
                continue

            raw_conf = entry.get("confidence", 1.0)
            if raw_conf is None:
                confidence = 1.0
            elif isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
                skipped_memories += 1
                continue
            else:
                conf_f = float(raw_conf)
                if not math.isfinite(conf_f):
                    skipped_memories += 1
                    continue
                confidence = max(0.0, min(1.0, conf_f))

            raw_fulfilled = entry.get("fulfilled_at")
            if raw_fulfilled is None or raw_fulfilled == "":
                fulfilled_at: str | None = None
            elif isinstance(raw_fulfilled, str):
                parsed_fulfilled = _parse_datetime(raw_fulfilled)
                if parsed_fulfilled is None:
                    skipped_memories += 1
                    continue
                fulfilled_at = _format_utc_sqlite_timestamp(parsed_fulfilled)
            else:
                skipped_memories += 1
                continue

            raw_updated = entry.get("updated_at")
            if raw_updated is None or raw_updated == "":
                updated_at: str | None = None
                imported_ms: int | None = None
            elif isinstance(raw_updated, str):
                parsed_updated = _parse_datetime(raw_updated)
                if parsed_updated is None:
                    skipped_memories += 1
                    continue
                imported_ms = _parse_timestamp_ms(raw_updated)
                if imported_ms is None:
                    skipped_memories += 1
                    continue
                updated_at = _format_utc_sqlite_timestamp(parsed_updated)
            else:
                skipped_memories += 1
                continue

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
            if not isinstance(entry, dict):
                skipped_affection += 1
                continue

            raw_uid = entry.get("user_id")
            if raw_uid is None:
                user_id = "default_user"
            else:
                uid_clean = _clean_text(raw_uid, _MAX_USER_ID_LEN)
                if uid_clean is None:
                    skipped_affection += 1
                    continue
                user_id = uid_clean

            raw_char = entry.get("character_name")
            if not isinstance(raw_char, str):
                skipped_affection += 1
                continue
            resolved_id = await _resolve_char_id(raw_char)
            if resolved_id is None or resolved_id <= 0:
                skipped_affection += 1
                continue
            character_id = resolved_id

            raw_score = entry.get("score")
            if isinstance(raw_score, bool) or not isinstance(raw_score, int):
                skipped_affection += 1
                continue
            score = max(0, min(100, raw_score))

            raw_level = entry.get("level")
            if raw_level is not None and (isinstance(raw_level, bool) or not isinstance(raw_level, int)):
                skipped_affection += 1
                continue
            level, _ = calculate_affection_level(score)

            raw_ic = entry.get("interaction_count", 0)
            if raw_ic is None:
                interaction_count = 0
            elif isinstance(raw_ic, bool) or not isinstance(raw_ic, int) or raw_ic < 0:
                skipped_affection += 1
                continue
            else:
                interaction_count = min(raw_ic, _MAX_INTERACTION_COUNT)

            raw_nick = entry.get("custom_nickname")
            if raw_nick is None:
                custom_nickname: str | None = None
            elif isinstance(raw_nick, str):
                nick_clean = raw_nick.strip()
                if not nick_clean:
                    custom_nickname = None
                elif len(nick_clean) > _MAX_CUSTOM_NICKNAME_LEN or "\x00" in nick_clean:
                    skipped_affection += 1
                    continue
                else:
                    custom_nickname = nick_clean
            else:
                skipped_affection += 1
                continue

            raw_last = entry.get("last_interaction")
            if raw_last is None or raw_last == "":
                last_interaction_date = ""
                aff_updated_at: str | None = None
            elif isinstance(raw_last, str):
                parsed_last = _parse_datetime(raw_last)
                if parsed_last is None:
                    skipped_affection += 1
                    continue
                utc_last = parsed_last.astimezone(timezone.utc)
                last_interaction_date = utc_last.date().isoformat()
                aff_updated_at = _format_utc_sqlite_timestamp(utc_last)
            else:
                skipped_affection += 1
                continue

            raw_emotion = entry.get("current_emotion")
            if raw_emotion is None or raw_emotion == "":
                imported_emotion: str | None = None
            else:
                imported_emotion = _clean_text(raw_emotion, _MAX_EMOTION_LEN)
                if imported_emotion is None:
                    skipped_affection += 1
                    continue

            raw_unlocked = entry.get("unlocked_dialogues")
            if raw_unlocked is None:
                imported_unlocked: list[str] = []
            elif isinstance(raw_unlocked, list):
                imported_unlocked = _sanitize_unlocked_dialogues(raw_unlocked)
            else:
                skipped_affection += 1
                continue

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

    restored_diary = 0
    raw_diary = companion.get("diary")
    for entry in raw_diary[:MAX_BACKUP_ENTRIES] if isinstance(raw_diary, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("character_name"), str):
            character_id = await _resolve_char_id(entry["character_name"]) or 0
            if character_id > 0:
                restored_diary += await restore_backup_entry(conn, character_id, entry)

    result = {
        "restored_memories": len(restored_memory_keys),
        "skipped_memories": skipped_memories,
        "restored_affection": len(restored_affection_keys),
        "skipped_affection": skipped_affection,
    }
    if restored_diary:
        result["restored_diary"] = restored_diary
    return result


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
                "SELECT m.id, m.session_id, m.role, m.content_chinese, m.content_japanese, m.created_at, m.lines_json, m.picture "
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
                        "lines": lines, **({"picture": row["picture"]} if row["picture"] else {}),
                    })
            companion = await _export_companion_snapshot(conn, messages_size=size)
            return {
                "format": "galgame2voice.chat", "version": 1,
                "exportedAt": datetime.now(timezone.utc).isoformat(),
                "sessions": list(sessions.values()), "activeId": next(iter(sessions), None), "global": {},
                "companion": companion,
                "savedLines": await list_star_marks(conn),
            }
        finally:
            await conn.rollback()
