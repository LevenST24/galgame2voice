"""
Session and message CRUD operations for SQLite persistence in galgame2voice.
"""

import json
import logging
import re
import sqlite3
import time
import uuid
from typing import Any

import aiosqlite

from galgame2voice.database.crud_modules.session_search import (
    _SEARCH_SNIPPET_MAX_LEN as _SEARCH_SNIPPET_MAX_LEN,
    _RE_WHITESPACE as _RE_WHITESPACE,
    _build_search_snippet as _build_search_snippet,
    _center_snippet as _center_snippet,
    _escape_like_pattern as _escape_like_pattern,
    _extract_lines_texts as _extract_lines_texts,
    _normalize_iso_timestamp as _normalize_iso_timestamp,
    search_messages as search_messages,
)
from galgame2voice.database.crud_modules.voice_profiles import get_active_voice_profile
from galgame2voice.database.migrations import init_schema_and_seeds
from galgame2voice.database.models import (
    decode_lines,
    MessageCreate,
    MessageResponse,
    SessionResponse,
)
from galgame2voice.database.session import immediate_transaction

logger = logging.getLogger("galgame2voice.database.crud_modules.sessions")

# settings_json key holding an imported backup's character name while no installed voice matched it.
# The browser never sends it, so a settings save carries it over until the session is bound.
CHARACTER_NAME_HINT = "characterName"

_COPIED_SESSION_COLUMNS = (
    "channel", "user_id", "voice_profile_id", "custom_system_prompt", "title", "settings_json", "token_budget")
_COPIED_MESSAGE_COLUMNS = (
    "role", "content_chinese", "content_japanese", "audio_url", "latency_ms", "created_at", "lines_json",
    "reply_to_message_id", "picture")

__all__ = [
    "DEFAULT_TOKEN_BUDGET",
    "get_or_create_session",
    "get_session",
    "upsert_session",
    "rename_session",
    "read_session_copy",
    "insert_session_copy",
    "copied_title",
    "fork_session",
    "list_sessions",
    "list_sessions_overview",
    "delete_session",
    "deleted_session_ids",
    "SessionDeletedError",
    "clear_session_messages",
    "add_message",
    "delete_message",
    "lookup_turn_reply",
    "get_recent_messages",
    "count_session_messages",
    "search_messages",
]

DEFAULT_TOKEN_BUDGET: int = 4096


class SessionDeletedError(LookupError):
    """Raised when attempting to recreate a session that was deleted."""


async def get_or_create_session(
    conn: aiosqlite.Connection,
    session_id: str,
    channel: str = "web",
    user_id: str = "",
) -> SessionResponse:
    """Fetches an existing session or creates a new one with default voice profile."""
    conn.row_factory = aiosqlite.Row
    try:
        cursor = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
        row = await cursor.fetchone()
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as err:
        if "no such table" in str(err).lower():
            await init_schema_and_seeds(conn)
            cursor = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
            row = await cursor.fetchone()
        else:
            raise

    if row:
        return SessionResponse(**dict(row))

    # Fetch default active voice profile
    active_profile = await get_active_voice_profile(conn)
    profile_id = active_profile.id if active_profile else None

    try:
        async with immediate_transaction(conn):
            await conn.execute("""
                INSERT INTO sessions (id, channel, user_id, voice_profile_id, token_budget)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING;
            """, (session_id, channel, user_id, profile_id, DEFAULT_TOKEN_BUDGET))
    except (sqlite3.IntegrityError, aiosqlite.IntegrityError):
        # Fallback if profile_id had a foreign key issue
        try:
            async with immediate_transaction(conn):
                await conn.execute("""
                    INSERT INTO sessions (id, channel, user_id, voice_profile_id, token_budget)
                    VALUES (?, ?, ?, NULL, ?)
                    ON CONFLICT(id) DO NOTHING;
                """, (session_id, channel, user_id, DEFAULT_TOKEN_BUDGET))
        except (sqlite3.IntegrityError, aiosqlite.IntegrityError):
            pass

    cursor = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
    row = await cursor.fetchone()
    if row:
        return SessionResponse(**dict(row))

    return SessionResponse(
        id=session_id,
        channel=channel,
        user_id=user_id,
        voice_profile_id=profile_id,
        token_budget=DEFAULT_TOKEN_BUDGET,
    )


async def get_session(conn: aiosqlite.Connection, session_id: str) -> SessionResponse | None:
    """Fetches a session by session ID."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
    row = await cursor.fetchone()
    if not row:
        return None
    return SessionResponse(**dict(row))


def _keep_character_name_hint(old_json: str | None, new_json: str) -> str:
    try:
        old, new = json.loads(old_json or "{}"), json.loads(new_json)
    except (TypeError, ValueError):
        return new_json
    hint = old.get(CHARACTER_NAME_HINT) if isinstance(old, dict) else None
    if not isinstance(hint, str) or not isinstance(new, dict) or CHARACTER_NAME_HINT in new:
        return new_json
    return json.dumps({**new, CHARACTER_NAME_HINT: hint}, ensure_ascii=False)


def _drop_character_name_hint(raw_json: str | None) -> str | None:
    try:
        data = json.loads(raw_json or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or CHARACTER_NAME_HINT not in data:
        return None
    data.pop(CHARACTER_NAME_HINT)
    return json.dumps(data, ensure_ascii=False)


async def upsert_session(
    conn: aiosqlite.Connection,
    session_id: str,
    title: str | None = None,
    channel: str = "web",
    user_id: str = "",
    voice_profile_id: int | None = None,
    custom_system_prompt: str | None = None,
    settings_json: str | None = None,
    update_voice_binding: bool = False,
) -> SessionResponse:
    """Persist metadata; update_voice_binding distinguishes explicit null from omission."""
    conn.row_factory = aiosqlite.Row
    clean_title = (title or "").strip()
    async with immediate_transaction(conn):
        if voice_profile_id is not None:
            cursor = await conn.execute("SELECT 1 FROM voice_profiles WHERE id = ?;", (voice_profile_id,))
            if await cursor.fetchone() is None:
                # The voice was deleted (another tab, a package removal); the page still sends its id.
                # Save the session unbound, as the delete already left it, instead of failing the foreign key.
                voice_profile_id, update_voice_binding = None, True
        cursor = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
        row = await cursor.fetchone()
        if row:
            updates = ["updated_at = CURRENT_TIMESTAMP"]
            params: list[Any] = []
            if title is not None:
                updates.append("title = ?")
                params.append(clean_title)
            if voice_profile_id is not None or update_voice_binding:
                updates.append("voice_profile_id = ?")
                params.append(voice_profile_id)
            if custom_system_prompt is not None:
                updates.append("custom_system_prompt = ?")
                params.append(custom_system_prompt)
            bound = voice_profile_id if voice_profile_id is not None or update_voice_binding else row["voice_profile_id"]
            if settings_json is not None:
                if bound is None:
                    settings_json = _keep_character_name_hint(row["settings_json"], settings_json)
                else:
                    settings_json = _drop_character_name_hint(settings_json) or settings_json
                updates.append("settings_json = ?")
                params.append(settings_json)
            elif bound is not None:
                cleaned = _drop_character_name_hint(row["settings_json"])
                if cleaned is not None:
                    updates.append("settings_json = ?")
                    params.append(cleaned)
            params.append(session_id)
            await conn.execute(f"UPDATE sessions SET {', '.join(updates)} WHERE id = ?;", params)
        else:
            if await deleted_session_ids(conn, session_id):
                raise SessionDeletedError("这个对话已经删除了，请刷新页面后新建对话。")
            if voice_profile_id is None and not update_voice_binding:
                active_p = await get_active_voice_profile(conn)
                voice_profile_id = active_p.id if active_p else None
            await conn.execute("""
                INSERT INTO sessions (id, channel, user_id, voice_profile_id, custom_system_prompt, title, settings_json, token_budget)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = COALESCE(excluded.title, sessions.title),
                    voice_profile_id = CASE WHEN ? THEN excluded.voice_profile_id
                        ELSE COALESCE(excluded.voice_profile_id, sessions.voice_profile_id) END,
                    custom_system_prompt = COALESCE(excluded.custom_system_prompt, sessions.custom_system_prompt),
                    settings_json = COALESCE(excluded.settings_json, sessions.settings_json),
                    updated_at = CURRENT_TIMESTAMP;
            """, (session_id, channel, user_id, voice_profile_id, custom_system_prompt, clean_title,
                  settings_json, DEFAULT_TOKEN_BUDGET, update_voice_binding))
        cursor = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
        new_row = await cursor.fetchone()
    return SessionResponse(**dict(new_row))


async def rename_session(
    conn: aiosqlite.Connection,
    session_id: str,
    title: str,
) -> dict[str, Any] | None:
    """Renames an existing session's title and bumps updated_at; returns None if missing."""
    conn.row_factory = aiosqlite.Row
    clean_title = (title or "").strip()
    async with immediate_transaction(conn):
        cursor = await conn.execute(
            "UPDATE sessions SET title = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?;",
            (clean_title, session_id),
        )
        if cursor.rowcount == 0:
            return None
        row_cursor = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
        row = await row_cursor.fetchone()
    if not row:
        return None
    return SessionResponse(**dict(row)).model_dump()


async def read_session_copy(
    conn: aiosqlite.Connection, session_id: str, up_to_message_id: int | None = None
) -> dict[str, Any] | None:
    """Everything needed to open the chat again as it is now, or as it was up to ``up_to_message_id``.

    Returns ``None`` if the session does not exist, and raises ``LookupError`` if
    ``up_to_message_id`` is provided but does not belong to it.
    """
    conn.row_factory = aiosqlite.Row
    cur = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
    source = await cur.fetchone()
    if not source:
        return None
    if up_to_message_id is not None:
        anchor_cur = await conn.execute(
            "SELECT id FROM messages WHERE session_id = ? AND id = ?;", (session_id, up_to_message_id)
        )
        if await anchor_cur.fetchone() is None:
            raise LookupError(f"Message {up_to_message_id} not found in session '{session_id}'")
    msg_cur = await conn.execute(
        "SELECT * FROM messages WHERE session_id = ? AND (? IS NULL OR id <= ?) ORDER BY id ASC;",
        (session_id, up_to_message_id, up_to_message_id),
    )
    return {
        "session": {key: source[key] for key in _COPIED_SESSION_COLUMNS},
        "messages": [{key: row[key] for key in ("id", *_COPIED_MESSAGE_COLUMNS)} for row in await msg_cur.fetchall()],
    }


async def insert_session_copy(
    conn: aiosqlite.Connection, copy: dict[str, Any], *, title: str, new_session_id: str | None = None
) -> tuple[dict[str, Any], dict[int, int]]:
    """Opens a copy from ``read_session_copy`` as a new chat, inside the caller's transaction.

    Returns the new chat and where each old message ID went.
    """
    conn.row_factory = aiosqlite.Row
    source = copy["session"]
    target_id = (new_session_id or "").strip() or f"s_{int(time.time()):x}_{uuid.uuid4().hex[:6]}"
    await conn.execute(
        """
        INSERT INTO sessions (
            id, channel, user_id, voice_profile_id,
            custom_system_prompt, title, settings_json, token_budget
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            target_id,
            source["channel"] or "web",
            source["user_id"] or "",
            source["voice_profile_id"],
            source["custom_system_prompt"],
            title,
            source["settings_json"],
            source["token_budget"] or DEFAULT_TOKEN_BUDGET,
        ),
    )

    id_map: dict[int, int] = {}
    columns = ", ".join(("session_id", *_COPIED_MESSAGE_COLUMNS))
    places = ", ".join("?" * (1 + len(_COPIED_MESSAGE_COLUMNS)))
    for message in copy["messages"]:
        reply_to = message["reply_to_message_id"]
        values = {**message, "reply_to_message_id": id_map.get(int(reply_to)) if reply_to is not None else None}
        ins = await conn.execute(
            f"INSERT INTO messages ({columns}) VALUES ({places});",
            (target_id, *(values[key] for key in _COPIED_MESSAGE_COLUMNS)),
        )
        if ins.lastrowid is not None:
            id_map[int(message["id"])] = int(ins.lastrowid)

    new_cur = await conn.execute("SELECT * FROM sessions WHERE id = ?;", (target_id,))
    new_row = await new_cur.fetchone()
    if not new_row:
        raise RuntimeError(f"Failed to retrieve copied session '{target_id}'")

    settings_dict: dict[str, Any] = {}
    if new_row["settings_json"]:
        try:
            parsed = json.loads(new_row["settings_json"])
            if isinstance(parsed, dict):
                settings_dict = parsed
        except (json.JSONDecodeError, TypeError, ValueError):
            settings_dict = {}
    if "voiceProfileId" in settings_dict:
        settings_dict["voiceProfileId"] = new_row["voice_profile_id"]
    settings_dict.pop(CHARACTER_NAME_HINT, None)
    return {
        "id": new_row["id"],
        "title": new_row["title"] or "新对话",
        "voice_profile_id": new_row["voice_profile_id"],
        "custom_system_prompt": new_row["custom_system_prompt"],
        "created_at": new_row["created_at"],
        "updated_at": new_row["updated_at"],
        "message_count": len(copy["messages"]),
        "settings": settings_dict,
    }, id_map


def copied_title(title: str | None, suffix: str) -> str:
    base = (title or "").strip() or "新对话"
    return f"{base[:max(1, 120 - len(suffix))]}{suffix}"


async def fork_session(
    conn: aiosqlite.Connection,
    source_session_id: str,
    *,
    up_to_message_id: int | None = None,
    title: str | None = None,
    new_session_id: str | None = None,
) -> dict[str, Any] | None:
    """Atomically branches a session (optionally truncated at up_to_message_id) into a new session.

    Returns ``None`` if ``source_session_id`` does not exist, and raises ``LookupError`` if
    ``up_to_message_id`` is provided but does not belong to ``source_session_id``.
    """
    async with immediate_transaction(conn):
        copy = await read_session_copy(conn, source_session_id, up_to_message_id)
        if copy is None:
            return None
        fork_title = title.strip() if title is not None else copied_title(copy["session"]["title"], " · 分支")
        session, id_map = await insert_session_copy(conn, copy, title=fork_title, new_session_id=new_session_id)
    return {
        "status": "ok",
        "source_session_id": source_session_id,
        "up_to_message_id": up_to_message_id,
        "copied_messages": len(copy["messages"]),
        "message_id_map": id_map,
        "session": session,
    }


async def list_sessions(conn: aiosqlite.Connection, limit: int = 50) -> list[SessionResponse]:
    """Lists sessions ordered by last updated timestamp."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?;", (limit,))
    rows = await cursor.fetchall()
    return [SessionResponse(**dict(r)) for r in rows]


async def list_sessions_overview(conn: aiosqlite.Connection, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """
    Returns sessions ordered by updated_at DESC, augmented with message count,
    last message preview, and dynamically inferred title if not explicitly set.
    """
    conn.row_factory = aiosqlite.Row
    try:
        cursor = await conn.execute("""
            SELECT
                s.*,
                (SELECT COUNT(*) FROM messages WHERE session_id = s.id) as message_count,
                -- A reply the model gave only in Japanese still has a last line to preview.
                (SELECT CASE WHEN TRIM(content_chinese) <> '' THEN content_chinese ELSE content_japanese END
                 FROM messages WHERE session_id = s.id ORDER BY id DESC LIMIT 1) as last_message,
                (SELECT content_chinese FROM messages WHERE session_id = s.id AND role = 'user' ORDER BY id ASC LIMIT 1) as first_user_message
            FROM sessions s
            ORDER BY s.updated_at DESC, s.id DESC
            LIMIT ? OFFSET ?;
        """, (limit, offset))
        rows = await cursor.fetchall()
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        await init_schema_and_seeds(conn)
        cursor = await conn.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?;", (limit, offset)
        )
        rows = await cursor.fetchall()

    result = []
    for r in rows:
        d = dict(r)
        explicit_title = str(d.get("title") or "").strip()
        if not explicit_title:
            first_user = str(d.get("first_user_message") or "").strip()
            if first_user:
                clean_preview = re.sub(r"[\r\n\t]+", " ", first_user).strip()
                explicit_title = clean_preview[:24]
            else:
                explicit_title = "新对话"
        d["title"] = explicit_title
        result.append(d)
    return result


async def delete_session(conn: aiosqlite.Connection, session_id: str) -> bool:
    """Delete records atomically; the retention worker owns shared audio files."""

    async with immediate_transaction(conn):
        await conn.execute("DELETE FROM messages WHERE session_id = ?;", (session_id,))
        cursor = await conn.execute("DELETE FROM sessions WHERE id = ?;", (session_id,))
        if cursor.rowcount > 0:
            await conn.execute("INSERT OR REPLACE INTO deleted_sessions (id) VALUES (?);", (session_id,))
    return cursor.rowcount > 0


async def deleted_session_ids(conn: aiosqlite.Connection, session_id: str | None = None) -> list[str]:
    """Deleted chats that have not been brought back, optionally only the given one."""
    query = "SELECT id FROM deleted_sessions d WHERE NOT EXISTS (SELECT 1 FROM sessions s WHERE s.id = d.id)"
    params: tuple[str, ...] = ()
    if session_id is not None:
        query += " AND d.id = ?"
        params = (session_id,)
    try:
        rows = await (await conn.execute(query + " ORDER BY d.deleted_at, d.id;", params)).fetchall()
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as err:
        # A database not set up yet (see get_or_create_session) has no deleted chats.
        if "no such table" in str(err).lower():
            return []
        raise
    return [row[0] for row in rows]


async def clear_session_messages(conn: aiosqlite.Connection, session_id: str) -> bool:
    """Clear records without unlinking shared cache or reference audio."""

    cleared = False
    async with immediate_transaction(conn):
        cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='session_messages';")
        if await cur.fetchone():
            cursor = await conn.execute("DELETE FROM session_messages WHERE session_id = ?;", (session_id,))
            if cursor.rowcount > 0:
                cleared = True

        cur_msg = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='messages';")
        if await cur_msg.fetchone():
            cursor = await conn.execute("DELETE FROM messages WHERE session_id = ?;", (session_id,))
            if cursor.rowcount > 0:
                cleared = True
            cur_sess = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sessions';")
            if await cur_sess.fetchone():
                await conn.execute("UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?;", (session_id,))

    return cleared


async def add_message(conn: aiosqlite.Connection, msg: MessageCreate) -> MessageResponse:
    """Appends a new conversation message to a session."""
    conn.row_factory = aiosqlite.Row
    # Ensure session exists
    await get_or_create_session(conn, msg.session_id)
    async with immediate_transaction(conn):
        cursor = await conn.execute("""
            INSERT INTO messages (session_id, role, content_chinese, content_japanese, audio_url, latency_ms, lines_json, reply_to_message_id, picture)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING *;
        """, (
            msg.session_id, msg.role, msg.content_chinese,
            msg.content_japanese, msg.audio_url, msg.latency_ms,
            json.dumps(msg.lines, ensure_ascii=False) if msg.lines is not None else None,
            getattr(msg, "reply_to_message_id", None), msg.picture,
        ))
        row = await cursor.fetchone()
        if not row and cursor.lastrowid:
            cur2 = await conn.execute("SELECT * FROM messages WHERE id = ?;", (cursor.lastrowid,))
            row = await cur2.fetchone()
        await conn.execute("UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?;", (msg.session_id,))
    if not row:
        raise RuntimeError(f"Failed to persist or retrieve message for session '{msg.session_id}'")
    return MessageResponse(**dict(row))


async def get_recent_messages(
    conn: aiosqlite.Connection,
    session_id: str,
    limit: int = 10,
    before_id: int | None = None,
) -> list[MessageResponse]:
    """Fetches the most recent messages for a session in chronological order."""
    conn.row_factory = aiosqlite.Row
    where_clause = "WHERE session_id = ? AND id < ?" if before_id is not None else "WHERE session_id = ?"
    params = (session_id, before_id, limit) if before_id is not None else (session_id, limit)
    try:
        cursor = await conn.execute(f"""
            SELECT * FROM (
                SELECT * FROM messages INDEXED BY idx_messages_session_id_desc
                {where_clause} ORDER BY id DESC LIMIT ?
            ) ORDER BY id ASC;
        """, params)
        rows = await cursor.fetchall()
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        cursor = await conn.execute(f"""
            SELECT * FROM (
                SELECT * FROM messages {where_clause} ORDER BY id DESC LIMIT ?
            ) ORDER BY id ASC;
        """, params)
        rows = await cursor.fetchall()
    return [MessageResponse(**dict(r)) for r in rows]


async def list_recent_scene_lines(
    conn: aiosqlite.Connection, session_id: str, limit: int = 50
) -> list[list[dict[str, Any]]]:
    """Lines of the latest assistant messages that mention a scene or a place, newest message first."""
    cursor = await conn.execute(
        """
        SELECT lines_json FROM messages
        WHERE session_id = ? AND role = 'assistant' AND (lines_json LIKE '%"scene"%' OR lines_json LIKE '%"place"%')
        ORDER BY id DESC LIMIT ?;
        """,
        (session_id, limit),
    )
    return [lines for row in await cursor.fetchall() if (lines := decode_lines(row[0]))]


async def count_session_messages(conn: aiosqlite.Connection, session_id: str) -> int:
    """Counts total messages recorded for a session."""
    cursor = await conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?;", (session_id,))
    row = await cursor.fetchone()
    return row[0] if row else 0


async def delete_message(conn: aiosqlite.Connection, message_id: int) -> None:
    """Deletes a message by its ID."""
    async with immediate_transaction(conn):
        await conn.execute("DELETE FROM messages WHERE id = ?;", (message_id,))


async def get_reply_for_user_message(
    conn: aiosqlite.Connection,
    session_id: str,
    user_message_id: int,
) -> MessageResponse | None:
    """Returns the saved assistant reply linked to a user message in this session, if any."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        """
        SELECT * FROM messages
        WHERE session_id = ? AND role = 'assistant' AND reply_to_message_id = ?
        ORDER BY id ASC LIMIT 1;
        """,
        (session_id, user_message_id),
    )
    row = await cursor.fetchone()
    return MessageResponse(**dict(row)) if row else None


async def lookup_turn_reply(
    conn: aiosqlite.Connection,
    session_id: str,
    user_message_id: int,
) -> dict[str, Any]:
    """
    Consistent read-only snapshot query for assistant reply linked to a specific user message.
    Uses a single SQL statement (LEFT JOIN) to guarantee an atomic snapshot across user and
    assistant rows, avoiding intermediate state anomalies (such as returning 'pending' during
    an atomic clear/delete of user and reply rows).

    Returns a dict with session_id, user_message_id, and status:
      - ready: user exists, exactly 1 matching assistant reply found -> includes message_id
      - pending: user exists, but no matching assistant reply committed yet
      - gone: user does not exist in this session (e.g. deleted, cleared, or wrong session)
      - ambiguous: multiple matching assistant replies exist (never arbitrarily pick one)
      - unavailable: database busy/locked
    """
    conn.row_factory = aiosqlite.Row
    query = """
        SELECT
            u.id AS user_id,
            a.id AS assistant_id
        FROM messages u
        LEFT JOIN messages a ON (
            a.session_id = u.session_id
            AND a.role = 'assistant'
            AND a.reply_to_message_id = u.id
        )
        WHERE u.session_id = ? AND u.id = ? AND u.role = 'user'
        ORDER BY a.id ASC;
    """
    try:
        cur = await conn.execute(query, (session_id, user_message_id))
        rows = await cur.fetchall()
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
        err_msg = str(exc).lower()
        if "busy" in err_msg or "locked" in err_msg:
            return {"session_id": session_id, "user_message_id": user_message_id, "status": "unavailable"}
        if "no such table" in err_msg:
            return {"session_id": session_id, "user_message_id": user_message_id, "status": "gone"}
        if "no such column" in err_msg:
            # Fallback for old schema without reply_to_message_id
            try:
                cur_user = await conn.execute(
                    "SELECT id FROM messages WHERE session_id = ? AND id = ? AND role = 'user';",
                    (session_id, user_message_id),
                )
                user_row = await cur_user.fetchone()
                return {
                    "session_id": session_id,
                    "user_message_id": user_message_id,
                    "status": "pending" if user_row else "gone",
                }
            except (sqlite3.OperationalError, aiosqlite.OperationalError) as fallback_exc:
                if "busy" in str(fallback_exc).lower() or "locked" in str(fallback_exc).lower():
                    return {"session_id": session_id, "user_message_id": user_message_id, "status": "unavailable"}
                return {"session_id": session_id, "user_message_id": user_message_id, "status": "gone"}
        raise

    if not rows:
        return {"session_id": session_id, "user_message_id": user_message_id, "status": "gone"}

    assistant_ids = [r["assistant_id"] for r in rows if r["assistant_id"] is not None]
    if not assistant_ids:
        return {"session_id": session_id, "user_message_id": user_message_id, "status": "pending"}
    elif len(assistant_ids) == 1:
        return {
            "session_id": session_id,
            "user_message_id": user_message_id,
            "status": "ready",
            "message_id": int(assistant_ids[0]),
        }
    else:
        return {"session_id": session_id, "user_message_id": user_message_id, "status": "ambiguous"}
