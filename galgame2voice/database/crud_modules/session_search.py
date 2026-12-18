"""
Cross-session message search operations for SQLite persistence in galgame2voice.
"""

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

import aiosqlite

__all__ = [
    "search_messages",
]

_RE_WHITESPACE = re.compile(r"\s+")
_SEARCH_SNIPPET_MAX_LEN = 140


def _escape_like_pattern(query: str) -> str:
    """Escapes SQLite LIKE wildcards (\\, %, _) for literal substring matching."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _normalize_iso_timestamp(value: Any) -> str:
    """Normalizes a SQLite TIMESTAMP/ISO string into UTC ISO-8601 (Python 3.10 safe)."""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_lines_texts(lines_json: str | None) -> list[str]:
    """Safely extracts human-readable zh/ja dialogue texts from lines_json."""
    if not lines_json:
        return []
    try:
        parsed = json.loads(lines_json)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    texts: list[str] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        for key in ("zh", "ja"):
            val = item.get(key)
            if isinstance(val, str):
                cleaned = _RE_WHITESPACE.sub(" ", val).strip()
                if cleaned:
                    texts.append(cleaned)
    return texts


def _center_snippet(text: str, query: str, max_len: int = _SEARCH_SNIPPET_MAX_LEN) -> str:
    """Returns a compact snippet centered around the first case-insensitive query match."""
    cleaned = _RE_WHITESPACE.sub(" ", text).strip()
    if len(cleaned) <= max_len:
        return cleaned
    idx = cleaned.lower().find(query.lower())
    if idx < 0:
        return cleaned[: max_len - 1].rstrip() + "…"
    half = max((max_len - len(query)) // 2, 0)
    start = max(0, idx - half)
    end = min(len(cleaned), start + max_len)
    if end - start < max_len:
        start = max(0, end - max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(cleaned) else ""
    budget = max_len - len(prefix) - len(suffix)
    if end - start > budget:
        if prefix and suffix:
            start += 1
            end = start + budget
        elif prefix:
            start = end - budget
        else:
            end = start + budget
    return f"{prefix}{cleaned[start:end].strip()}{suffix}"


def _build_search_snippet(
    query: str,
    content_chinese: str | None,
    content_japanese: str | None,
    lines_json: str | None,
    *,
    max_len: int = _SEARCH_SNIPPET_MAX_LEN,
) -> str:
    """Builds a clean human-readable snippet without ever leaking raw JSON syntax."""
    q_lower = query.lower()
    line_texts = _extract_lines_texts(lines_json)
    for text in line_texts:
        if q_lower in text.lower():
            return _center_snippet(text, query, max_len=max_len)

    for raw in (content_chinese, content_japanese):
        if isinstance(raw, str) and raw.strip():
            cleaned = _RE_WHITESPACE.sub(" ", raw).strip()
            if q_lower in cleaned.lower():
                return _center_snippet(cleaned, query, max_len=max_len)

    for fallback in (*line_texts, content_chinese or "", content_japanese or ""):
        cleaned = _RE_WHITESPACE.sub(" ", fallback).strip()
        if cleaned:
            return _center_snippet(cleaned, query, max_len=max_len)
    return ""


async def search_messages(
    conn: aiosqlite.Connection,
    query: str,
    *,
    character_id: int | None = None,
    role: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only cross-session message search across Chinese, Japanese, and lines_json text."""
    trimmed = (query or "").strip()
    if not trimmed:
        return {
            "query": "",
            "total": 0,
            "limit": limit,
            "offset": offset,
            "has_more": False,
            "results": [],
        }

    pattern = _escape_like_pattern(trimmed)
    where_clauses = [
        "("
        "LOWER(COALESCE(m.content_chinese, '')) LIKE LOWER(?) ESCAPE '\\' "
        "OR LOWER(COALESCE(m.content_japanese, '')) LIKE LOWER(?) ESCAPE '\\' "
        "OR ("
        "m.lines_json IS NOT NULL "
        "AND json_valid(m.lines_json) "
        "AND EXISTS ("
        "SELECT 1 FROM json_each(m.lines_json) AS je "
        "WHERE LOWER(COALESCE(CASE WHEN je.type = 'object' THEN json_extract(je.value, '$.zh') END, '')) LIKE LOWER(?) ESCAPE '\\' "
        "OR LOWER(COALESCE(CASE WHEN je.type = 'object' THEN json_extract(je.value, '$.ja') END, '')) LIKE LOWER(?) ESCAPE '\\'"
        ")"
        ")"
        ")"
    ]
    params: list[Any] = [pattern, pattern, pattern, pattern]

    if character_id is not None:
        where_clauses.append("s.voice_profile_id = ?")
        params.append(character_id)
    if role is not None:
        where_clauses.append("m.role = ?")
        params.append(role)

    where_sql = " AND ".join(where_clauses)
    conn.row_factory = aiosqlite.Row
    try:
        count_cur = await conn.execute(
            f"""
            SELECT COUNT(*) AS cnt
            FROM messages m
            INNER JOIN sessions s ON s.id = m.session_id
            WHERE {where_sql};
            """,
            params,
        )
        count_row = await count_cur.fetchone()
        total = int(count_row["cnt"]) if count_row else 0

        if total == 0 or offset >= total:
            return {
                "query": trimmed,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": False,
                "results": [],
            }

        rows_cur = await conn.execute(
            f"""
            SELECT
                m.id AS message_id,
                m.session_id AS session_id,
                s.title AS session_title,
                (SELECT fm.content_chinese
                 FROM messages fm
                 WHERE fm.session_id = s.id AND fm.role = 'user'
                 ORDER BY fm.id ASC LIMIT 1) AS first_user_message,
                s.voice_profile_id AS character_id,
                m.role AS role,
                m.content_chinese AS content_chinese,
                m.content_japanese AS content_japanese,
                m.lines_json AS lines_json,
                m.created_at AS created_at
            FROM messages m
            INNER JOIN sessions s ON s.id = m.session_id
            WHERE {where_sql}
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT ? OFFSET ?;
            """,
            [*params, limit, offset],
        )
        rows = await rows_cur.fetchall()
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
        if "no such table" in str(exc).lower():
            return {
                "query": trimmed,
                "total": 0,
                "limit": limit,
                "offset": offset,
                "has_more": False,
                "results": [],
            }
        raise

    results: list[dict[str, Any]] = []
    for row in rows:
        title = str(row["session_title"] or "").strip()
        if not title:
            first_user = str(row["first_user_message"] or "").strip()
            title = _RE_WHITESPACE.sub(" ", first_user).strip()[:24] if first_user else "新对话"
        snippet = _build_search_snippet(
            trimmed,
            row["content_chinese"],
            row["content_japanese"],
            row["lines_json"],
        )
        results.append(
            {
                "message_id": int(row["message_id"]),
                "session_id": str(row["session_id"]),
                "session_title": title,
                "character_id": int(row["character_id"]) if row["character_id"] is not None else None,
                "role": str(row["role"]),
                "snippet": snippet,
                "created_at": _normalize_iso_timestamp(row["created_at"]),
            }
        )

    return {
        "query": trimmed,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": (offset + len(results)) < total,
        "results": results,
    }
