"""「换个回答」, 「改这句」 and 「收回」: the last reply steps aside for a new one, and comes back if none is kept.

The reply a new one replaced stays here for 「换回上一个」 until the app closes or the chat goes on.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, immediate_transaction
from galgame2voice.services.chat_pipelines.earlier_chat import shorten_line
from galgame2voice.utils.error_types import ConfigurationSelectionError

_MAX_SHOWN_REPLY_CHARS = 600

logger = logging.getLogger("galgame2voice.services.chat_pipelines.reply_redo")


@dataclass(frozen=True)
class TakenBack:
    """What ``put_back_reply`` needs to restore the turn as it was."""

    question: dict[str, Any]
    reply: dict[str, Any]
    before: dict[str, Any] | None = None
    memories: list[dict[str, Any]] = field(default_factory=list)
    edited: bool = False


_MAX_REPLACED = 64
_replaced: OrderedDict[tuple[str, str], TakenBack] = OrderedDict()

_UNAVAILABLE = "这条回答已经不是最后一条了，请刷新页面后再试。"


def _keep_replaced(db_path: str | Path, session_id: str, taken: TakenBack) -> None:
    key = (str(db_path), session_id)
    _replaced[key] = taken
    _replaced.move_to_end(key)
    while len(_replaced) > _MAX_REPLACED:
        _replaced.popitem(last=False)


def keep_replaced_reply(db_path: str | Path, session_id: str, taken: TakenBack) -> None:
    """Remembers the reply a new one has just replaced. An edited question has nothing to go back to."""
    if not taken.edited:
        _keep_replaced(db_path, session_id, taken)


async def _last_messages(conn: aiosqlite.Connection, session_id: str) -> list[dict[str, Any]]:
    conn.row_factory = aiosqlite.Row
    rows = await conn.execute_fetchall(
        "SELECT * FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 3;", (session_id,)
    )
    return [dict(row) for row in rows]


async def swap_reply(db_path: str | Path, session_id: str, reply_id: int) -> int:
    """「换回上一个」: puts the replaced reply back in place of ``reply_id``, which can be swapped back in turn.

    Returns the ID of the reply now in the chat.
    """
    taken = _replaced.get((str(db_path), session_id))
    async with get_db(db_path) as conn, immediate_transaction(conn):
        rows = await _last_messages(conn, session_id)
        if taken is None or len(rows) < 2 or rows[0]["id"] != reply_id or rows[1]["id"] != taken.question["id"]:
            raise ConfigurationSelectionError(_UNAVAILABLE, error_code="REDO_UNAVAILABLE", status_code=409)
        await crud.delete_message(conn, reply_id)
        await _insert_missing(conn, "messages", [taken.reply])
    _keep_replaced(db_path, session_id, TakenBack(taken.question, rows[0]))
    return int(taken.reply["id"])


async def take_back_reply(
    conn: aiosqlite.Connection, session_id: str, reply_id: int, prompt: str, *, edited: bool = False
) -> TakenBack:
    """Removes the session's last reply, leaving its question unanswered.

    With ``edited`` the question's text becomes ``prompt``, and what was learned from the old text is
    forgotten, unless the player has corrected it since.
    The caller holds the transaction in which the question is asked again.
    """
    rows = await _last_messages(conn, session_id)
    if (
        len(rows) < 2 or rows[0]["id"] != reply_id or rows[0]["role"] != "assistant" or rows[1]["role"] != "user"
        or (not edited and rows[1]["content_chinese"].strip() != prompt.strip())
    ):
        raise ConfigurationSelectionError(_UNAVAILABLE, error_code="REDO_UNAVAILABLE", status_code=409)
    question_id, memories = rows[1]["id"], []
    if edited:
        learned = "FROM user_memories WHERE source_message_id = ? AND updated_at = created_at"
        memories = [dict(row) for row in await conn.execute_fetchall(f"SELECT * {learned};", (question_id,))]
        await conn.execute(f"DELETE {learned};", (question_id,))
        await conn.execute("UPDATE messages SET content_chinese = ? WHERE id = ?;", (prompt, question_id))
    await crud.delete_message(conn, reply_id)
    return TakenBack(rows[1], rows[0], rows[2] if len(rows) > 2 else None, memories, edited)


async def take_back_exchange(db_path: str | Path, session_id: str, reply_id: int) -> None:
    """「收回」: the last question, its reply and what was learned from it are gone for good."""
    async with get_db(db_path) as conn, immediate_transaction(conn):
        taken = await take_back_reply(conn, session_id, reply_id, "", edited=True)
        await crud.delete_message(conn, taken.question["id"])
    _replaced.pop((str(db_path), session_id), None)


def build_redo_wish_hint(taken: TakenBack, wish: str) -> str:
    """「提个要求」: the reply being replaced and what the player wants instead. Empty without a wish."""
    if not (wish := shorten_line(wish)):
        return ""
    reply = shorten_line(taken.reply["content_chinese"] or "", _MAX_SHOWN_REPLY_CHARS)
    return (
        f"【重新回答】对玩家的最后一句话，你原来的回答是「{reply}」，玩家想换一个，要求是：「{wish}」。"
        "照这个要求重新回答那句话，说出不一样的内容；和前面关于长短、语气的要求冲突时以它为准，人设和回复格式不变。"
        "原来的回答就当没说过，不要提到它，也不要提到这个要求。"
    )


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


__all__ = ["TakenBack", "build_redo_wish_hint", "keep_replaced_reply", "put_back_reply", "swap_reply", "take_back_exchange", "take_back_reply"]
