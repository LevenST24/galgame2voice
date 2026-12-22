"""「换个回答」: the last reply steps aside for a new one, and comes back if none is kept."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import aiosqlite

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, immediate_transaction
from galgame2voice.utils.error_types import ConfigurationSelectionError

logger = logging.getLogger("galgame2voice.services.chat_pipelines.reply_redo")


async def take_back_reply(
    conn: aiosqlite.Connection, session_id: str, reply_id: int, prompt: str
) -> list[dict[str, Any]]:
    """Removes the session's last reply, leaving its question unanswered.

    Returns what ``put_back_reply`` needs: the message before them, if any, the question and the reply.
    The caller holds the transaction in which the question is asked again.
    """
    conn.row_factory = aiosqlite.Row
    async with conn.execute(
        "SELECT * FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 3;", (session_id,)
    ) as cursor:
        rows = [dict(row) for row in await cursor.fetchall()]
    if (
        len(rows) < 2 or rows[0]["id"] != reply_id or rows[0]["role"] != "assistant"
        or rows[1]["role"] != "user" or rows[1]["content_chinese"].strip() != prompt.strip()
    ):
        raise ConfigurationSelectionError(
            "这条回答已经不是最后一条了，请刷新页面后再试。", error_code="REDO_UNAVAILABLE", status_code=409
        )
    await crud.delete_message(conn, reply_id)
    return rows[::-1]


async def put_back_reply(db_path: str | Path, session_id: str, rows: list[dict[str, Any]]) -> None:
    """Restores the question and its old reply as they were. Failures are logged, never raised."""
    try:
        async with get_db(db_path) as conn:
            async with immediate_transaction(conn):
                if await crud.get_session(conn, session_id) is None:
                    return
                # The chat was cleared meanwhile: nothing from before may come back.
                for before in rows[:-2]:
                    if not await conn.execute_fetchall("SELECT 1 FROM messages WHERE id = ?;", (before["id"],)):
                        return
                for row in rows[-2:]:
                    await conn.execute(
                        f"INSERT OR IGNORE INTO messages ({', '.join(row)}) VALUES ({', '.join('?' * len(row))});",
                        tuple(row.values()),
                    )
    except Exception as exc:
        logger.warning("Could not restore the previous reply of session %s: %s", session_id, exc)


__all__ = ["put_back_reply", "take_back_reply"]
