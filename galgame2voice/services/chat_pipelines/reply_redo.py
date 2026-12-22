"""「换个回答」 and 「改这句」: the last reply steps aside for a new one, and comes back if none is kept."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, immediate_transaction
from galgame2voice.utils.error_types import ConfigurationSelectionError

logger = logging.getLogger("galgame2voice.services.chat_pipelines.reply_redo")


@dataclass(frozen=True)
class TakenBack:
    """What ``put_back_reply`` needs to restore the turn as it was."""

    question: dict[str, Any]
    reply: dict[str, Any]
    before: dict[str, Any] | None = None
    memories: list[dict[str, Any]] = field(default_factory=list)


async def take_back_reply(
    conn: aiosqlite.Connection, session_id: str, reply_id: int, prompt: str, *, edited: bool = False
) -> TakenBack:
    """Removes the session's last reply, leaving its question unanswered.

    With ``edited`` the question's text becomes ``prompt``, and what was learned from the old text is
    forgotten, unless the player has corrected it since.
    The caller holds the transaction in which the question is asked again.
    """
    conn.row_factory = aiosqlite.Row
    async with conn.execute(
        "SELECT * FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 3;", (session_id,)
    ) as cursor:
        rows = [dict(row) for row in await cursor.fetchall()]
    if (
        len(rows) < 2 or rows[0]["id"] != reply_id or rows[0]["role"] != "assistant" or rows[1]["role"] != "user"
        or (not edited and rows[1]["content_chinese"].strip() != prompt.strip())
    ):
        raise ConfigurationSelectionError(
            "这条回答已经不是最后一条了，请刷新页面后再试。", error_code="REDO_UNAVAILABLE", status_code=409
        )
    question_id, memories = rows[1]["id"], []
    if edited:
        learned = "FROM user_memories WHERE source_message_id = ? AND updated_at = created_at"
        memories = [dict(row) for row in await conn.execute_fetchall(f"SELECT * {learned};", (question_id,))]
        await conn.execute(f"DELETE {learned};", (question_id,))
        await conn.execute("UPDATE messages SET content_chinese = ? WHERE id = ?;", (prompt, question_id))
    await crud.delete_message(conn, reply_id)
    return TakenBack(rows[1], rows[0], rows[2] if len(rows) > 2 else None, memories)


async def _insert_missing(conn: aiosqlite.Connection, table: str, rows: Iterable[dict[str, Any]]) -> None:
    for row in rows:
        await conn.execute(
            f"INSERT OR IGNORE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))});",
            tuple(row.values()),
        )


async def put_back_reply(db_path: str | Path, session_id: str, taken: TakenBack) -> None:
    """Restores the question and its old reply as they were. Failures are logged, never raised."""
    question, before = taken.question, taken.before
    try:
        async with get_db(db_path) as conn:
            async with immediate_transaction(conn):
                if await crud.get_session(conn, session_id) is None:
                    return
                # The chat was cleared meanwhile: nothing from before may come back.
                if before and not await conn.execute_fetchall("SELECT 1 FROM messages WHERE id = ?;", (before["id"],)):
                    return
                await _insert_missing(conn, "messages", [question])
                await conn.execute(
                    "UPDATE messages SET content_chinese = ? WHERE id = ?;", (question["content_chinese"], question["id"])
                )
                await _insert_missing(conn, "messages", [taken.reply])
                await _insert_missing(conn, "user_memories", taken.memories)
    except Exception as exc:
        logger.warning("Could not restore the previous reply of session %s: %s", session_id, exc)


__all__ = ["TakenBack", "put_back_reply", "take_back_reply"]
