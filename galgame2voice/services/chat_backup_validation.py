"""Validation, sanitization, timestamp, and companion restore helpers for chat backups."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import math
from typing import Any, Sequence
import unicodedata

from fastapi import HTTPException

from galgame2voice.database.crud_modules.memory_affection import calculate_affection_level
from galgame2voice.services.background_manifest import BACKGROUND_ID_RE
from galgame2voice.services.character_identity import (
    AmbiguousProfileName,
    identity_key,
    resolve_profile_for_query,
)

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

_ADV_ENUMS = {
    "advPrimaryLanguage": {"zh", "ja"},
    "advSubtitleLanguage": {"zh", "ja", "none"},
    "advAutoMode": {"normal", "voice-priority"},
    "advBgTime": {"auto", "day", "evening", "night"},
}
_ADV_RANGES = {
    "advWindowOpacity": 100,
    "advTextIntervalMs": 100,
    "advAutoBaseMs": 6000,
    "advAutoPerCharMs": 200,
}
# ECMAScript trim (pickSettings), which differs from Python str.strip for BOM/NEL.
# The browser enforces the 40-grapheme player-name limit with Intl.Segmenter.
# The server only bounds the length, so it never drops a name the browser accepts.
_PLAYER_NAME_MAX_CODEPOINTS = 400
_JS_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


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
    if key in {"advInterruptVoice", "advBlink", "advLipSync"}:
        return type(value) is bool
    if key in _ADV_ENUMS:
        return isinstance(value, str) and value in _ADV_ENUMS[key]
    if key in _ADV_RANGES:
        # JSON numbers have one type in JS: 75.0 is an integer there, true is not.
        return (
            type(value) in {int, float}
            and 0 <= value <= _ADV_RANGES[key]
            and math.isfinite(value)
            and int(value) == value
        )
    if key == "advPlayerName":
        return (
            isinstance(value, str)
            and bool(value.strip(_JS_WHITESPACE))
            and len(value) <= _PLAYER_NAME_MAX_CODEPOINTS
        )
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


def validate_companion_payload_bounds(
    companion: dict[str, Any] | None,
    *,
    max_memories: int = MAX_COMPANION_MEMORIES,
    max_affection: int = MAX_COMPANION_AFFECTION,
    max_text: int = MAX_COMPANION_TEXT,
) -> int:
    """Validates companion backup payload size/count bounds and returns serialized length."""
    if companion is None:
        return 0
    memories = companion.get("memories")
    if isinstance(memories, list) and len(memories) > max_memories:
        raise ValueError("备份中的记忆数量超过上限，请拆分后导入，当前记录未修改。")
    affection = companion.get("affection")
    if isinstance(affection, list) and len(affection) > max_affection:
        raise ValueError("备份中的好感记录数量超过上限，请拆分后导入，当前记录未修改。")
    try:
        encoded = json.dumps(companion, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("备份中的记忆与好感数据格式无效，当前记录未修改。") from exc
    if len(encoded) > max_text:
        raise ValueError("备份中的记忆与好感数据过大，请拆分后导入，当前记录未修改。")
    if not memories and not affection and len(encoded) <= _COMPANION_WRAPPER_OVERHEAD:
        return 0
    return len(encoded)


def build_profile_lookup(
    rows: Sequence[Any],
) -> tuple[dict[str, int | None], dict[str, int | None]]:
    """Builds exact-name and identity-key lookup maps from voice_profiles rows."""
    exact_by_name: dict[str, int | None] = {}
    key_by_name: dict[str, int | None] = {}
    for row in rows:
        raw_name = str(row["name"] or "").strip()
        pid = int(row["id"])
        if raw_name:
            exact_by_name[raw_name] = None if raw_name in exact_by_name else pid
        key = identity_key(raw_name)
        if key:
            key_by_name[key] = None if key in key_by_name else pid
    return exact_by_name, key_by_name


async def resolve_companion_character_id(
    character_name: str,
    rows: Sequence[Any],
    exact_by_name: dict[str, int | None],
    key_by_name: dict[str, int | None],
) -> int | None:
    """Resolves a companion entry's character_name to a unique voice_profiles.id."""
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
    try:
        profile, _, _ = await asyncio.to_thread(resolve_profile_for_query, rows, cleaned)
    except AmbiguousProfileName:
        key_by_name[key] = None
        return None
    resolved = int(profile["id"]) if profile is not None else None
    key_by_name[key] = resolved
    return resolved


def parse_memory_entry(entry: Any) -> dict[str, Any] | None:
    """Validates and normalizes a single companion memory backup entry."""
    if not isinstance(entry, dict):
        return None

    raw_uid = entry.get("user_id")
    if raw_uid is None:
        user_id = "default_user"
    else:
        uid_clean = _clean_text(raw_uid, _MAX_USER_ID_LEN)
        if uid_clean is None:
            return None
        user_id = uid_clean

    raw_char = entry.get("character_name")
    if raw_char is not None and not isinstance(raw_char, str):
        return None

    category = _clean_text(entry.get("category"), _MAX_MEMORY_FIELD_LEN)
    fact_key = _clean_text(entry.get("fact_key"), _MAX_MEMORY_FIELD_LEN)
    fact_value = _clean_text(entry.get("fact_value"), _MAX_MEMORY_FIELD_LEN)
    if category is None or fact_key is None or fact_value is None:
        return None

    raw_conf = entry.get("confidence", 1.0)
    if raw_conf is None:
        confidence = 1.0
    elif isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        return None
    else:
        conf_f = float(raw_conf)
        if not math.isfinite(conf_f):
            return None
        confidence = max(0.0, min(1.0, conf_f))

    raw_fulfilled = entry.get("fulfilled_at")
    if raw_fulfilled is None or raw_fulfilled == "":
        fulfilled_at: str | None = None
    elif isinstance(raw_fulfilled, str):
        parsed_fulfilled = _parse_datetime(raw_fulfilled)
        if parsed_fulfilled is None:
            return None
        fulfilled_at = _format_utc_sqlite_timestamp(parsed_fulfilled)
    else:
        return None

    raw_updated = entry.get("updated_at")
    if raw_updated is None or raw_updated == "":
        updated_at: str | None = None
        imported_ms: int | None = None
    elif isinstance(raw_updated, str):
        parsed_updated = _parse_datetime(raw_updated)
        if parsed_updated is None:
            return None
        imported_ms = _parse_timestamp_ms(raw_updated)
        if imported_ms is None:
            return None
        updated_at = _format_utc_sqlite_timestamp(parsed_updated)
    else:
        return None

    return {
        "user_id": user_id,
        "character_name": raw_char,
        "category": category,
        "fact_key": fact_key,
        "fact_value": fact_value,
        "confidence": confidence,
        "fulfilled_at": fulfilled_at,
        "updated_at": updated_at,
        "imported_ms": imported_ms,
    }


def parse_affection_entry(entry: Any) -> dict[str, Any] | None:
    """Validates and normalizes a single companion affection backup entry."""
    if not isinstance(entry, dict):
        return None

    raw_uid = entry.get("user_id")
    if raw_uid is None:
        user_id = "default_user"
    else:
        uid_clean = _clean_text(raw_uid, _MAX_USER_ID_LEN)
        if uid_clean is None:
            return None
        user_id = uid_clean

    raw_char = entry.get("character_name")
    if not isinstance(raw_char, str):
        return None

    raw_score = entry.get("score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, int):
        return None
    score = max(0, min(100, raw_score))

    raw_level = entry.get("level")
    if raw_level is not None and (isinstance(raw_level, bool) or not isinstance(raw_level, int)):
        return None
    level, _ = calculate_affection_level(score)

    raw_ic = entry.get("interaction_count", 0)
    if raw_ic is None:
        interaction_count = 0
    elif isinstance(raw_ic, bool) or not isinstance(raw_ic, int) or raw_ic < 0:
        return None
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
            return None
        else:
            custom_nickname = nick_clean
    else:
        return None

    raw_last = entry.get("last_interaction")
    if raw_last is None or raw_last == "":
        last_interaction_date = ""
        aff_updated_at: str | None = None
    elif isinstance(raw_last, str):
        parsed_last = _parse_datetime(raw_last)
        if parsed_last is None:
            return None
        utc_last = parsed_last.astimezone(timezone.utc)
        last_interaction_date = utc_last.date().isoformat()
        aff_updated_at = _format_utc_sqlite_timestamp(utc_last)
    else:
        return None

    raw_emotion = entry.get("current_emotion")
    if raw_emotion is None or raw_emotion == "":
        imported_emotion: str | None = None
    else:
        imported_emotion = _clean_text(raw_emotion, _MAX_EMOTION_LEN)
        if imported_emotion is None:
            return None

    raw_unlocked = entry.get("unlocked_dialogues")
    if raw_unlocked is None:
        imported_unlocked: list[str] = []
    elif isinstance(raw_unlocked, list):
        imported_unlocked = _sanitize_unlocked_dialogues(raw_unlocked)
    else:
        return None

    return {
        "user_id": user_id,
        "character_name": raw_char,
        "score": score,
        "level": level,
        "interaction_count": interaction_count,
        "custom_nickname": custom_nickname,
        "last_interaction_date": last_interaction_date,
        "aff_updated_at": aff_updated_at,
        "imported_emotion": imported_emotion,
        "imported_unlocked": imported_unlocked,
    }
