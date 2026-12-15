"""
User and character memory CRUD operations for SQLite persistence in galgame2voice.
"""

from datetime import datetime, timezone
from typing import Any

import aiosqlite

from galgame2voice.database.models import (
    UserMemoryCreate,
    UserMemoryResponse,
)
from galgame2voice.database.session import immediate_transaction
from galgame2voice.services.memory_layers import classify_memory_layer

_INSERT_DEFAULT_AFFECTION_SQL = """
    INSERT INTO character_affection (
        user_id, character_id, affection_score, affection_level, current_emotion,
        interaction_count, daily_points_earned, last_interaction_date, unlocked_dialogues, custom_nickname
    ) VALUES (?, ?, 0, 1, 'normal', 0, 0, '', '[]', NULL)
    ON CONFLICT(user_id, character_id) DO NOTHING;
"""

__all__ = [
    "create_memory",
    "get_memory",
    "list_memories",
    "delete_memory_by_key",
    "list_character_memories",
    "delete_character_memory",
    "update_character_memory",
    "upsert_memory",
    "record_memory_recall_batch",
]


async def create_memory(conn: aiosqlite.Connection, memory: UserMemoryCreate) -> UserMemoryResponse:
    conn.row_factory = aiosqlite.Row
    async with immediate_transaction(conn):
        cursor = await conn.execute("""
            INSERT INTO user_memories (
                user_id, character_id, category, fact_key, fact_value,
                confidence, source_message_id, recall_count, last_recalled_at, fulfilled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING *;
        """, (
            memory.user_id, memory.character_id, memory.category, memory.fact_key, memory.fact_value,
            memory.confidence, memory.source_message_id, memory.recall_count, memory.last_recalled_at,
            memory.fulfilled_at,
        ))
        row = await cursor.fetchone()
        if not row and cursor.lastrowid:
            cur2 = await conn.execute("SELECT * FROM user_memories WHERE id = ?;", (cursor.lastrowid,))
            row = await cur2.fetchone()
    if not row:
        raise RuntimeError("Failed to persist user memory")
    return UserMemoryResponse(**dict(row))


async def get_memory(conn: aiosqlite.Connection, memory_id: int) -> UserMemoryResponse | None:
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("SELECT * FROM user_memories WHERE id = ?;", (memory_id,))
    row = await cursor.fetchone()
    if not row:
        return None
    return UserMemoryResponse(**dict(row))


async def list_memories(
    conn: aiosqlite.Connection,
    user_id: str = "default_user",
    character_id: int | None = None,
    category: str | None = None,
    limit: int = 100
) -> list[UserMemoryResponse]:
    conn.row_factory = aiosqlite.Row
    if character_id is not None:
        # UNION ALL lets SQLite perform a streaming MERGE over
        # idx_user_memories_user_char_updated(user_id, character_id, updated_at DESC)
        # with zero TEMP B-TREE sorting while still preserving legacy NULL-character rows.
        if category:
            query = (
                "SELECT * FROM user_memories "
                "WHERE user_id = ? AND character_id = ? AND category = ? "
                "UNION ALL "
                "SELECT * FROM user_memories "
                "WHERE user_id = ? AND character_id IS NULL AND category = ? "
                "ORDER BY updated_at DESC LIMIT ?;"
            )
            params: tuple[Any, ...] = (user_id, character_id, category, user_id, category, limit)
        else:
            query = (
                "SELECT * FROM user_memories "
                "WHERE user_id = ? AND character_id = ? "
                "UNION ALL "
                "SELECT * FROM user_memories "
                "WHERE user_id = ? AND character_id IS NULL "
                "ORDER BY updated_at DESC LIMIT ?;"
            )
            params = (user_id, character_id, user_id, limit)
        cursor = await conn.execute(query, params)
    else:
        if category:
            query = (
                "SELECT * FROM user_memories "
                "WHERE user_id = ? AND category = ? "
                "ORDER BY updated_at DESC LIMIT ?;"
            )
            params = (user_id, category, limit)
        else:
            query = (
                "SELECT * FROM user_memories "
                "WHERE user_id = ? "
                "ORDER BY updated_at DESC LIMIT ?;"
            )
            params = (user_id, limit)
        cursor = await conn.execute(query, params)
    rows = await cursor.fetchall()
    return [UserMemoryResponse(**dict(r)) for r in rows]


async def delete_memory_by_key(
    conn: aiosqlite.Connection,
    user_id: str,
    character_id: int,
    fact_key: str,
) -> bool:
    async with immediate_transaction(conn):
        cursor = await conn.execute(
            "DELETE FROM user_memories WHERE user_id = ? AND character_id = ? AND fact_key = ?;",
            (user_id, character_id, fact_key),
        )
    return cursor.rowcount > 0


async def list_character_memories(
    conn: aiosqlite.Connection, user_id: str, character_id: int
) -> list[UserMemoryResponse]:
    """Lists memories belonging strictly to (user_id, character_id), newest first."""
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute(
        "SELECT * FROM user_memories WHERE user_id = ? AND character_id = ? "
        "ORDER BY updated_at DESC, id DESC;",
        (user_id, character_id),
    )
    rows = await cursor.fetchall()
    return [UserMemoryResponse(**dict(r)) for r in rows]


async def delete_character_memory(
    conn: aiosqlite.Connection, memory_id: int, user_id: str, character_id: int
) -> bool:
    """Deletes one memory owned by (user_id, character_id); deleting a nickname also clears it as custom_nickname."""
    deleted = False
    async with immediate_transaction(conn):
        cursor = await conn.execute(
            "SELECT category, fact_value FROM user_memories WHERE id = ? AND user_id = ? AND character_id = ?;",
            (memory_id, user_id, character_id),
        )
        row = await cursor.fetchone()
        if row:
            category, fact_value = row[0], row[1]
            await conn.execute("DELETE FROM user_memories WHERE id = ?;", (memory_id,))
            if category == "nickname":
                await conn.execute(
                    "UPDATE character_affection SET custom_nickname = NULL, updated_at = CURRENT_TIMESTAMP "
                    "WHERE user_id = ? AND character_id = ? AND custom_nickname = ?;",
                    (user_id, character_id, fact_value),
                )
            deleted = True
    return deleted


async def update_character_memory(
    conn: aiosqlite.Connection,
    memory_id: int,
    user_id: str,
    character_id: int,
    *,
    fact_value: str | None = None,
    fulfilled: bool | None = None,
) -> UserMemoryResponse | None:
    """Updates fact_value and/or promise fulfillment for one memory owned by (user_id, character_id).

    Raises ValueError("只有约定类记忆才能标记完成") if ``fulfilled`` is set on a non-promise memory.
    Syncs ``character_affection.custom_nickname`` when editing a ``nickname`` memory.
    """
    conn.row_factory = aiosqlite.Row
    async with immediate_transaction(conn):
        cursor = await conn.execute(
            "SELECT * FROM user_memories WHERE id = ? AND user_id = ? AND character_id = ?;",
            (memory_id, user_id, character_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None

        category = str(row["category"] or "")
        fact_key = str(row["fact_key"] or "")
        if fulfilled is not None and classify_memory_layer(category, fact_key) != "promise":
            raise ValueError("只有约定类记忆才能标记完成")

        set_clauses: list[str] = []
        params: list[Any] = []
        if fact_value is not None:
            set_clauses.append("fact_value = ?")
            params.append(fact_value)
        if fulfilled is not None:
            fulfilled_ts = datetime.now(timezone.utc).isoformat() if fulfilled else None
            set_clauses.append("fulfilled_at = ?")
            params.append(fulfilled_ts)
        set_clauses.append("updated_at = CURRENT_TIMESTAMP")
        params.append(memory_id)

        cur_upd = await conn.execute(
            f"UPDATE user_memories SET {', '.join(set_clauses)} WHERE id = ? RETURNING *;",
            tuple(params),
        )
        updated_row = await cur_upd.fetchone()

        if fact_value is not None and category == "nickname":
            cur_aff = await conn.execute(
                "UPDATE character_affection SET custom_nickname = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE user_id = ? AND character_id = ?;",
                (fact_value, user_id, character_id),
            )
            if cur_aff.rowcount == 0:
                await conn.execute(_INSERT_DEFAULT_AFFECTION_SQL, (user_id, character_id))
                await conn.execute(
                    "UPDATE character_affection SET custom_nickname = ?, updated_at = CURRENT_TIMESTAMP "
                    "WHERE user_id = ? AND character_id = ?;",
                    (fact_value, user_id, character_id),
                )

    if updated_row is None:
        return None
    return UserMemoryResponse(**dict(updated_row))


async def upsert_memory(conn: aiosqlite.Connection, memory: UserMemoryCreate) -> UserMemoryResponse | None:
    conn.row_factory = aiosqlite.Row
    character_id = memory.character_id if memory.character_id is not None else 1
    async with immediate_transaction(conn):
        cursor = await conn.execute("""
            INSERT INTO user_memories (
                user_id, character_id, category, fact_key, fact_value,
                confidence, source_message_id, recall_count, last_recalled_at, fulfilled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
            ON CONFLICT(user_id, character_id, fact_key) DO UPDATE SET
                fact_value = excluded.fact_value,
                category = excluded.category,
                confidence = excluded.confidence,
                source_message_id = COALESCE(excluded.source_message_id, source_message_id),
                fulfilled_at = excluded.fulfilled_at,
                updated_at = CURRENT_TIMESTAMP
            RETURNING *;
        """, (
            memory.user_id, character_id, memory.category, memory.fact_key, memory.fact_value,
            memory.confidence, memory.source_message_id, memory.fulfilled_at,
        ))
        row = await cursor.fetchone()
        if not row:
            cur2 = await conn.execute(
                "SELECT * FROM user_memories WHERE user_id = ? AND character_id = ? AND fact_key = ?;",
                (memory.user_id, character_id, memory.fact_key),
            )
            row = await cur2.fetchone()
    return UserMemoryResponse(**dict(row)) if row else None


async def record_memory_recall_batch(conn: aiosqlite.Connection, memory_ids: list[int]) -> None:
    """Records recall for multiple memories in a single transaction."""
    ids = list(dict.fromkeys(memory_ids))
    if not ids:
        return
    async with immediate_transaction(conn):
        chunk_size = 500
        for idx in range(0, len(ids), chunk_size):
            batch = ids[idx:idx + chunk_size]
            placeholders = ",".join("?" for _ in batch)
            await conn.execute(
                f"UPDATE user_memories "
                f"SET recall_count = recall_count + 1, last_recalled_at = CURRENT_TIMESTAMP "
                f"WHERE id IN ({placeholders});",
                tuple(batch),
            )
