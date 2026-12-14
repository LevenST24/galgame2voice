"""
User memory and character affection CRUD operations for SQLite persistence in galgame2voice.
"""

from datetime import date, datetime, timezone
import json
import logging
from typing import Any, Callable

import aiosqlite

from galgame2voice.database.models import (
    CharacterAffectionResponse,
    CharacterAffectionUpdate,
    UserMemoryCreate,
    UserMemoryResponse,
)
from galgame2voice.database.session import immediate_transaction
from galgame2voice.services.memory_layers import classify_memory_layer

logger = logging.getLogger("galgame2voice.database.crud_modules.memory_affection")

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
    "list_character_memories",
    "delete_character_memory",
    "update_character_memory",
    "upsert_memory",
    "record_memory_recall_batch",
    "calculate_affection_level",
    "_format_affection_response",
    "_build_default_affection_response",
    "get_or_create_character_affection",
    "get_user_affections_for_profiles",
    "get_character_affection",
    "update_character_affection",
    "unlock_character_dialogues",
    "increment_affection",
    "apply_turn_affection",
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


def calculate_affection_level(score: int) -> tuple[int, str]:
    """Calculates intimacy tier (1-5) and Chinese tier name from 0-100 score."""
    clamped = max(0, min(100, score))
    if clamped >= 80:
        return 5, "恋慕/誓约"
    elif clamped >= 60:
        return 4, "亲密/依赖"
    elif clamped >= 40:
        return 3, "友好/信任"
    elif clamped >= 20:
        return 2, "熟悉/同伴"
    else:
        return 1, "初识/生疏"


def _format_affection_response(row_dict: dict[str, Any]) -> CharacterAffectionResponse:
    d = dict(row_dict)
    raw_unlocked = d.get("unlocked_dialogues", "[]")
    if isinstance(raw_unlocked, str):
        try:
            d["unlocked_dialogues"] = json.loads(raw_unlocked)
        except Exception:
            d["unlocked_dialogues"] = []
    elif not isinstance(raw_unlocked, list):
        d["unlocked_dialogues"] = []

    level, level_name = calculate_affection_level(d.get("affection_score", 0))
    d["affection_level"] = level
    d["level_name"] = level_name
    return CharacterAffectionResponse(**d)


def _build_default_affection_response(user_id: str, character_id: int) -> CharacterAffectionResponse:
    """Builds a default blank affection record response."""
    return CharacterAffectionResponse(
        id=0,
        user_id=user_id,
        character_id=character_id,
        affection_score=0,
        affection_level=1,
        level_name="初识/生疏",
        current_emotion="normal",
        interaction_count=0,
        daily_points_earned=0,
        last_interaction_date="",
        unlocked_dialogues=[],
        custom_nickname=None,
    )


async def get_or_create_character_affection(
    conn: aiosqlite.Connection,
    user_id: str = "default_user",
    character_id: int = 1
) -> CharacterAffectionResponse:
    existing = await get_character_affection(conn, user_id=user_id, character_id=character_id)
    if existing is not None:
        return existing

    conn.row_factory = aiosqlite.Row
    async with immediate_transaction(conn):
        cursor = await conn.execute(
            """
            INSERT INTO character_affection (
                user_id, character_id, affection_score, affection_level, current_emotion,
                interaction_count, daily_points_earned, last_interaction_date, unlocked_dialogues, custom_nickname
            ) VALUES (?, ?, 0, 1, 'normal', 0, 0, '', '[]', NULL)
            ON CONFLICT(user_id, character_id) DO NOTHING
            RETURNING *;
            """,
            (user_id, character_id),
        )
        inserted_row = await cursor.fetchone()
    if inserted_row is not None:
        return _format_affection_response(dict(inserted_row))

    created = await get_character_affection(conn, user_id=user_id, character_id=character_id)
    if created is not None:
        return created

    return _build_default_affection_response(user_id=user_id, character_id=character_id)


async def get_user_affections_for_profiles(
    conn: aiosqlite.Connection,
    user_id: str = "default_user",
    profile_ids: list[int] | None = None,
) -> dict[int, CharacterAffectionResponse]:
    """
    Fetches character affections for multiple profiles in a single batched query,
    preserving get-or-create semantics per profile.
    """
    if not profile_ids:
        return {}

    conn.row_factory = aiosqlite.Row
    placeholders = ",".join("?" for _ in profile_ids)
    cursor = await conn.execute(f"""
        SELECT * FROM character_affection WHERE user_id = ? AND character_id IN ({placeholders});
    """, [user_id, *profile_ids])
    rows = await cursor.fetchall()
    result_map: dict[int, CharacterAffectionResponse] = {
        row["character_id"]: _format_affection_response(dict(row))
        for row in rows
    }

    missing_ids = [pid for pid in profile_ids if pid not in result_map]
    if missing_ids:
        async with immediate_transaction(conn):
            insert_params = [(user_id, pid) for pid in missing_ids]
            await conn.executemany(_INSERT_DEFAULT_AFFECTION_SQL, insert_params)

        missing_placeholders = ",".join("?" for _ in missing_ids)
        cursor = await conn.execute(f"""
            SELECT * FROM character_affection WHERE user_id = ? AND character_id IN ({missing_placeholders});
        """, [user_id, *missing_ids])
        new_rows = await cursor.fetchall()
        for row in new_rows:
            result_map[row["character_id"]] = _format_affection_response(dict(row))

        for pid in missing_ids:
            if pid not in result_map:
                result_map[pid] = _build_default_affection_response(user_id=user_id, character_id=pid)

    return result_map


async def get_character_affection(
    conn: aiosqlite.Connection,
    user_id: str = "default_user",
    character_id: int = 1
) -> CharacterAffectionResponse | None:
    conn.row_factory = aiosqlite.Row
    cursor = await conn.execute("""
        SELECT * FROM character_affection WHERE user_id = ? AND character_id = ?;
    """, (user_id, character_id))
    row = await cursor.fetchone()
    if not row:
        return None
    return _format_affection_response(dict(row))


async def update_character_affection(
    conn: aiosqlite.Connection,
    user_id: str = "default_user",
    character_id: int = 1,
    updates: CharacterAffectionUpdate | None = None
) -> CharacterAffectionResponse | None:
    if not updates:
        return await get_or_create_character_affection(conn, user_id, character_id)

    fields = []
    values: list[Any] = []
    up_dict = updates.model_dump(exclude_unset=True)

    if "affection_score" in up_dict and up_dict["affection_score"] is not None:
        score = max(0, min(100, up_dict["affection_score"]))
        fields.append("affection_score = ?")
        values.append(score)
        level, _ = calculate_affection_level(score)
        fields.append("affection_level = ?")
        values.append(level)
    # The level always follows the score (reads recompute it). Writing a level on its
    # own would leave a stale column that increment_affection used to compare against.
    up_dict.pop("affection_level", None)

    for k, v in up_dict.items():
        if k == "affection_score":
            continue
        if v is not None:
            if k == "unlocked_dialogues":
                fields.append("unlocked_dialogues = ?")
                values.append(json.dumps(v, ensure_ascii=False))
            else:
                fields.append(f"{k} = ?")
                values.append(v)

    if not fields:
        return await get_or_create_character_affection(conn, user_id, character_id)

    conn.row_factory = aiosqlite.Row
    fields.append("updated_at = CURRENT_TIMESTAMP")
    values.extend([user_id, character_id])
    query = (
        f"UPDATE character_affection SET {', '.join(fields)} "
        "WHERE user_id = ? AND character_id = ? RETURNING *;"
    )
    params = tuple(values)
    async with immediate_transaction(conn):
        cursor = await conn.execute(query, params)
        row = await cursor.fetchone()
        if row is None:
            await conn.execute(_INSERT_DEFAULT_AFFECTION_SQL, (user_id, character_id))
            cursor = await conn.execute(query, params)
            row = await cursor.fetchone()

    if row is not None:
        return _format_affection_response(dict(row))
    return await get_character_affection(conn, user_id, character_id)


async def unlock_character_dialogues(
    conn: aiosqlite.Connection,
    user_id: str,
    character_id: int,
    dialogue_ids_to_add: list[str],
) -> list[str]:
    """
    Atomically appends new dialogue IDs to unlocked_dialogues under an immediate transaction.
    Guarantees no lost updates or race conditions when concurrent requests unlock dialogues.
    """
    if not dialogue_ids_to_add:
        aff = await get_character_affection(conn, user_id, character_id)
        return aff.unlocked_dialogues if aff else []

    async with immediate_transaction(conn):
        cursor = await conn.execute(
            "SELECT unlocked_dialogues FROM character_affection WHERE user_id = ? AND character_id = ?;",
            (user_id, character_id),
        )
        row = await cursor.fetchone()
        if row is None:
            await conn.execute(_INSERT_DEFAULT_AFFECTION_SQL, (user_id, character_id))
            raw_json = "[]"
        else:
            raw_json = row[0] or "[]"
        try:
            current_list = json.loads(raw_json) if raw_json else []
            if not isinstance(current_list, list):
                current_list = []
        except Exception:
            current_list = []

        seen = set(current_list)
        changed = False
        for d_id in dialogue_ids_to_add:
            if d_id and d_id not in seen:
                current_list.append(d_id)
                seen.add(d_id)
                changed = True

        if changed:
            await conn.execute(
                "UPDATE character_affection SET unlocked_dialogues = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE user_id = ? AND character_id = ?;",
                (json.dumps(current_list, ensure_ascii=False), user_id, character_id),
            )
    return current_list


async def increment_affection(
    conn: aiosqlite.Connection,
    user_id: str,
    character_id: int,
    delta_points: int,
    emotion: str | None = None,
    daily_limit: int = 15,
    today_date_str: str | None = None
) -> tuple[CharacterAffectionResponse, int, bool]:
    """
    Increments affection with daily cap checking atomically in a single transaction.
    Returns (updated_affection, actual_points_gained, did_level_up).
    """
    today = today_date_str or date.today().isoformat()
    conn.row_factory = aiosqlite.Row

    async with immediate_transaction(conn):
        cursor = await conn.execute(
            "SELECT affection_score, daily_points_earned, last_interaction_date "
            "FROM character_affection WHERE user_id = ? AND character_id = ?;",
            (user_id, character_id),
        )
        row = await cursor.fetchone()
        if row is None:
            await conn.execute(_INSERT_DEFAULT_AFFECTION_SQL, (user_id, character_id))
            old_score = 0
            daily_before = 0
        else:
            old_score = row[0]
            daily_before = row[1] if row[2] == today else 0

        old_level, _ = calculate_affection_level(old_score)
        daily_remaining = max(0, daily_limit - daily_before)
        pts_to_add = min(max(0, delta_points), daily_remaining)
        new_score = min(100, max(0, old_score + pts_to_add))
        new_daily = daily_before + pts_to_add
        new_level, _ = calculate_affection_level(new_score)

        cur_upd = await conn.execute("""
            UPDATE character_affection
            SET interaction_count = interaction_count + 1,
                last_interaction_date = ?,
                daily_points_earned = ?,
                affection_score = ?,
                affection_level = ?,
                current_emotion = COALESCE(?, current_emotion),
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND character_id = ?
            RETURNING *;
        """, (today, new_daily, new_score, new_level, emotion, user_id, character_id))
        updated_row = await cur_upd.fetchone()

    updated = (
        _format_affection_response(dict(updated_row))
        if updated_row is not None
        else await get_or_create_character_affection(conn, user_id, character_id)
    )
    actual_gain = pts_to_add
    level_up = new_level > old_level
    return updated, actual_gain, level_up


async def apply_turn_affection(
    conn: aiosqlite.Connection,
    user_id: str,
    character_id: int,
    delta_points: int,
    daily_limit: int = 15,
    resolve_emotion: Callable[[CharacterAffectionResponse], str | None] | None = None,
    collect_dialogue_ids: Callable[[CharacterAffectionResponse], list[str]] | None = None,
    today_date_str: str | None = None,
    resolve_delta: Callable[[CharacterAffectionResponse], int] | None = None,
) -> tuple[CharacterAffectionResponse, int, bool]:
    """
    Atomically reads current affection, resolves emotion, applies daily-capped points
    (or bounded negative penalties), and unlocks milestone/easter-egg dialogues in a
    single immediate transaction (1 SELECT + 1 UPDATE ... RETURNING * on existing rows).
    """
    today = today_date_str or date.today().isoformat()
    conn.row_factory = aiosqlite.Row

    async with immediate_transaction(conn):
        cursor = await conn.execute(
            "SELECT * FROM character_affection WHERE user_id = ? AND character_id = ?;",
            (user_id, character_id),
        )
        row = await cursor.fetchone()
        if row is None:
            await conn.execute(_INSERT_DEFAULT_AFFECTION_SQL, (user_id, character_id))
            current = _build_default_affection_response(user_id=user_id, character_id=character_id)
        else:
            current = _format_affection_response(dict(row))

        emotion = resolve_emotion(current) if resolve_emotion is not None else None
        effective_delta = resolve_delta(current) if resolve_delta is not None else delta_points

        old_score = current.affection_score
        old_level, _ = calculate_affection_level(old_score)
        daily_before = current.daily_points_earned if current.last_interaction_date == today else 0
        if effective_delta >= 0:
            daily_remaining = max(0, daily_limit - daily_before)
            pts_to_add = min(effective_delta, daily_remaining)
            new_score = min(100, max(0, old_score + pts_to_add))
            new_daily = daily_before + pts_to_add
        else:
            new_score = max(0, old_score + effective_delta)
            pts_to_add = new_score - old_score
            new_daily = daily_before
        new_level, new_level_name = calculate_affection_level(new_score)

        unlocked_list = list(current.unlocked_dialogues)
        unlocked_changed = False
        if collect_dialogue_ids is not None:
            post_view = current.model_copy(
                update={
                    "affection_score": new_score,
                    "affection_level": new_level,
                    "level_name": new_level_name,
                    "daily_points_earned": new_daily,
                    "last_interaction_date": today,
                    "current_emotion": emotion or current.current_emotion,
                    "unlocked_dialogues": unlocked_list,
                }
            )
            seen = set(unlocked_list)
            for d_id in collect_dialogue_ids(post_view):
                if d_id and d_id not in seen:
                    unlocked_list.append(d_id)
                    seen.add(d_id)
                    unlocked_changed = True

        if unlocked_changed:
            cur_upd = await conn.execute(
                """
                UPDATE character_affection
                SET interaction_count = interaction_count + 1,
                    last_interaction_date = ?,
                    daily_points_earned = ?,
                    affection_score = ?,
                    affection_level = ?,
                    current_emotion = COALESCE(?, current_emotion),
                    unlocked_dialogues = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ? AND character_id = ?
                RETURNING *;
                """,
                (
                    today,
                    new_daily,
                    new_score,
                    new_level,
                    emotion,
                    json.dumps(unlocked_list, ensure_ascii=False),
                    user_id,
                    character_id,
                ),
            )
        else:
            cur_upd = await conn.execute(
                """
                UPDATE character_affection
                SET interaction_count = interaction_count + 1,
                    last_interaction_date = ?,
                    daily_points_earned = ?,
                    affection_score = ?,
                    affection_level = ?,
                    current_emotion = COALESCE(?, current_emotion),
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ? AND character_id = ?
                RETURNING *;
                """,
                (today, new_daily, new_score, new_level, emotion, user_id, character_id),
            )
        updated_row = await cur_upd.fetchone()

    updated = (
        _format_affection_response(dict(updated_row))
        if updated_row is not None
        else await get_or_create_character_affection(conn, user_id, character_id)
    )
    return updated, pts_to_add, new_level > old_level
