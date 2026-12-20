"""
Cross-session message search operations for SQLite persistence in galgame2voice.
"""

import base64
import binascii
import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

import aiosqlite

__all__ = [
    "InvalidSearchCursorError",
    "search_messages",
]

_RE_WHITESPACE = re.compile(r"\s+")
_ASCII_LETTERS_RE = re.compile(r"[A-Za-z]")
_SEARCH_SNIPPET_MAX_LEN = 140


def _has_json_escape_char(text: str) -> bool:
    """Returns True if text contains characters that JSON serialization may backslash-escape."""
    return any(ch in ('"', "\\", "/") or ord(ch) < 0x20 for ch in text)


def _build_match_expr(column_sql: str, use_instr: bool) -> str:
    """Builds a substring match predicate (instr for non-ASCII-letter queries, LIKE otherwise)."""
    if use_instr:
        return f"instr({column_sql}, ?) > 0"
    return f"{column_sql} LIKE ? ESCAPE '\\'"


def _build_lines_match_clause(use_instr: bool, *, guard_json_valid: bool) -> str:
    """Builds an escape-safe prefiltered single-parse json_tree predicate over top-level zh/ja keys."""
    prefilter = _build_match_expr("m.lines_json", use_instr)
    value_match = _build_match_expr("jt.value", use_instr)
    valid_guard = "AND json_valid(m.lines_json) " if guard_json_valid else ""
    return (
        "("
        "m.lines_json IS NOT NULL "
        f"AND ({prefilter} OR instr(m.lines_json, ?) > 0) "
        f"{valid_guard}"
        "AND EXISTS ("
        "SELECT 1 FROM json_tree(m.lines_json) AS jt "
        "WHERE jt.key IN ('zh', 'ja') "
        "AND jt.path != '$' "
        "AND instr(substr(jt.path, 3), '.') = 0 "
        "AND instr(substr(jt.path, 3), '[') = 0 "
        f"AND {value_match}"
        ")"
        ")"
    )


class InvalidSearchCursorError(ValueError):
    """Raised when a ``cursor`` passed to :func:`search_messages` cannot be decoded."""


def _encode_cursor(created_at: Any, message_id: int) -> str:
    """Encodes the sort key of the last returned row as an opaque URL-safe cursor."""
    raw = json.dumps([None if created_at is None else str(created_at), int(message_id)], ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, int]:
    """Decodes a cursor made by :func:`_encode_cursor` into ``(created_at, message_id)``."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        created_at, message_id = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise InvalidSearchCursorError("invalid search cursor") from exc
    if not isinstance(created_at, str) or not isinstance(message_id, int) or isinstance(message_id, bool):
        raise InvalidSearchCursorError("invalid search cursor")
    return created_at, message_id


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


def _empty_page(query: str, limit: int, offset: int, total: int | None) -> dict[str, Any]:
    return {
        "query": query,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": False,
        "next_cursor": None,
        "results": [],
    }


async def search_messages(
    conn: aiosqlite.Connection,
    query: str,
    *,
    character_id: int | None = None,
    role: str | None = None,
    limit: int = 30,
    offset: int = 0,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Read-only cross-session message search across Chinese, Japanese, and lines_json text.

    Results are ordered newest first by ``(created_at, id)``. Pass the previous page's
    ``next_cursor`` as ``cursor`` to fetch the next page: unlike ``offset``, the cursor
    keeps its place when matching messages are added or deleted between pages. A
    cursor page skips the match count (``total`` is ``None``), so later pages scan
    the history once instead of twice.
    """
    trimmed = (query or "").strip()
    after: tuple[str, int] | None = _decode_cursor(cursor) if cursor else None
    if not trimmed:
        return _empty_page("", limit, offset, 0)

    use_instr = _ASCII_LETTERS_RE.search(trimmed) is None
    needle = trimmed if use_instr else _escape_like_pattern(trimmed)
    escape_sentinel = "\\" if _has_json_escape_char(trimmed) else "\\u"

    async def _run_search(guard_json_valid: bool) -> list[aiosqlite.Row]:
        where_clauses: list[str] = []
        params: list[Any] = []

        # Put cheap selective filters before the text/JSON predicate.
        if character_id is not None:
            where_clauses.append("s.voice_profile_id = ?")
            params.append(character_id)
        if role is not None:
            where_clauses.append("m.role = ?")
            params.append(role)
        if after is not None:
            where_clauses.append("m.created_at <= ? AND (m.created_at < ? OR m.id < ?)")
            params.extend([after[0], after[0], after[1]])

        zh_expr = _build_match_expr("m.content_chinese", use_instr)
        ja_expr = _build_match_expr("m.content_japanese", use_instr)
        lines_expr = _build_lines_match_clause(use_instr, guard_json_valid=guard_json_valid)
        where_clauses.append(f"({zh_expr} OR {ja_expr} OR {lines_expr})")
        params.extend([needle, needle, needle, escape_sentinel, needle])

        where_sql = " AND ".join(where_clauses)
        first_user_subquery = (
            "CASE WHEN m.id IS NOT NULL THEN ("
            "SELECT fm.content_chinese "
            "FROM messages fm "
            "WHERE fm.session_id = s.id AND fm.role = 'user' "
            "ORDER BY fm.id ASC LIMIT 1"
            ") END AS first_user_message"
        )

        if after is not None:
            # Cursor pages skip total counting and stream backwards along idx_messages_created_at.
            sql = f"""
                SELECT
                    m.id AS message_id,
                    m.session_id AS session_id,
                    s.title AS session_title,
                    {first_user_subquery},
                    s.voice_profile_id AS character_id,
                    m.role AS role,
                    m.content_chinese AS content_chinese,
                    m.content_japanese AS content_japanese,
                    m.lines_json AS lines_json,
                    m.created_at AS created_at,
                    NULL AS total_matches
                FROM messages m
                INNER JOIN sessions s ON s.id = m.session_id
                WHERE {where_sql}
                ORDER BY m.created_at DESC, m.id DESC
                LIMIT ?;
            """
            cur = await conn.execute(sql, [*params, limit + 1])
            return list(await cur.fetchall())

        # Materialize only matching (id, created_at) keys once so total count and page slice
        # share one scan even when offset exceeds total, and defer heavy columns/subqueries
        # to at most limit + 1 outer rows.
        sql = f"""
            WITH matched AS MATERIALIZED (
                SELECT m.id AS message_id, m.created_at AS created_at
                FROM messages m
                INNER JOIN sessions s ON s.id = m.session_id
                WHERE {where_sql}
            ),
            page AS (
                SELECT message_id, created_at
                FROM matched
                ORDER BY created_at DESC, message_id DESC
                LIMIT ? OFFSET ?
            )
            SELECT
                m.id AS message_id,
                m.session_id AS session_id,
                s.title AS session_title,
                {first_user_subquery},
                s.voice_profile_id AS character_id,
                m.role AS role,
                m.content_chinese AS content_chinese,
                m.content_japanese AS content_japanese,
                m.lines_json AS lines_json,
                m.created_at AS created_at,
                c.total_matches AS total_matches
            FROM (SELECT COUNT(*) AS total_matches FROM matched) AS c
            LEFT JOIN page AS p ON 1 = 1
            LEFT JOIN messages AS m ON m.id = p.message_id
            LEFT JOIN sessions AS s ON s.id = m.session_id
            ORDER BY p.created_at DESC, p.message_id DESC;
        """
        cur = await conn.execute(sql, [*params, limit + 1, page_offset])
        return list(await cur.fetchall())

    page_offset = 0 if after is not None else offset
    conn.row_factory = aiosqlite.Row
    try:
        raw_rows = await _run_search(guard_json_valid=False)
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
        msg_lower = str(exc).lower()
        if "malformed json" in msg_lower:
            raw_rows = await _run_search(guard_json_valid=True)
        elif "no such table" in msg_lower:
            return _empty_page(trimmed, limit, offset, None if after is not None else 0)
        else:
            raise

    total: int | None = None
    if after is None:
        total = int(raw_rows[0]["total_matches"]) if raw_rows else 0
        rows = [row for row in raw_rows if row["message_id"] is not None]
    else:
        rows = raw_rows

    has_more = len(rows) > limit
    rows = rows[:limit]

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

    next_cursor = _encode_cursor(rows[-1]["created_at"], rows[-1]["message_id"]) if has_more and rows else None
    return {
        "query": trimmed,
        "total": total,
        "limit": limit,
        "offset": page_offset,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "results": results,
    }
