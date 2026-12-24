"""「存档」: moments of a chat the player saved, each of which can be opened again as a chat of its own.

A save holds its own copy of the chat, so taking lines back or deleting the chat does not change it.
What the character remembers and feels belongs to the character, not to a chat: loading does not rewind it.
"""

from __future__ import annotations

import json
from typing import Any

import aiosqlite

from galgame2voice.database.crud_modules.sessions import copied_title, insert_session_copy, read_session_copy
from galgame2voice.database.session import immediate_transaction

MAX_SAVES = 100
_MAX_LINE_CHARS = 80
_LOADED = " · 读档"


class SaveSlotError(ValueError):
    """Told to the player as it is."""


class SaveGoneError(LookupError):
    pass


async def list_saves(conn: aiosqlite.Connection) -> list[dict[str, Any]]:
    """The newest first."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        "SELECT id, character_name, title, last_line, picture, message_count, saved_at FROM save_slots ORDER BY id DESC"
    )
    return [dict(row) for row in await cursor.fetchall()]


async def count_saves(conn: aiosqlite.Connection) -> int:
    [[count]] = await conn.execute_fetchall("SELECT COUNT(*) FROM save_slots")
    return count


async def save_chat(conn: aiosqlite.Connection, session_id: str, picture: str) -> int:
    """``picture``: the stage as a data URL, or empty."""
    async with immediate_transaction(conn):
        copy = await read_session_copy(conn, session_id)
        if copy is None or not copy["messages"]:
            raise SaveSlotError("这段聊天还没有开始，聊几句再存吧。")
        if await count_saves(conn) >= MAX_SAVES:
            raise SaveSlotError(f"存档已经有 {MAX_SAVES} 个了，先删掉几个不要的。")
        names = await conn.execute_fetchall(
            "SELECT name FROM voice_profiles WHERE id = ?", (copy["session"]["voice_profile_id"],)
        )
        cursor = await conn.execute(
            "INSERT INTO save_slots (character_name, title, last_line, picture, message_count, chat_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                names[0][0] if names else "",
                copy["session"]["title"] or "",
                " ".join((copy["messages"][-1]["content_chinese"] or "").split())[:_MAX_LINE_CHARS],
                picture,
                len(copy["messages"]),
                json.dumps(copy, ensure_ascii=False),
            ),
        )
    return int(cursor.lastrowid or 0)


async def load_save(conn: aiosqlite.Connection, save_id: int) -> dict[str, Any]:
    """Opens the saved moment as a new chat; the save and the chat it came from stay as they are."""
    async with immediate_transaction(conn):
        rows = list(await conn.execute_fetchall("SELECT chat_json FROM save_slots WHERE id = ?", (save_id,)))
        if not rows:
            raise SaveGoneError(save_id)
        copy = json.loads(rows[0][0])
        character = copy["session"]["voice_profile_id"]
        if character is not None and not await conn.execute_fetchall(
            "SELECT 1 FROM voice_profiles WHERE id = ?", (character,)
        ):
            raise SaveSlotError("这个存档里的角色已经删掉了，重新导入这个角色后就能读。")
        title = copy["session"]["title"] or ""
        session, id_map = await insert_session_copy(
            conn, copy, title=title if title.endswith(_LOADED) else copied_title(title, _LOADED)
        )
    return {"session": session, "last_message_id": id_map[int(copy["messages"][-1]["id"])]}


async def delete_save(conn: aiosqlite.Connection, save_id: int) -> None:
    await conn.execute("DELETE FROM save_slots WHERE id = ?", (save_id,))
    await conn.commit()
