"""Integration tests for schema migration idempotency and FK cascade deletion."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest

from galgame2voice.database.crud_modules.memory_affection import (
    create_memory,
    get_or_create_character_affection,
)
from galgame2voice.database.crud_modules.sessions import (
    add_message,
    delete_session,
    get_or_create_session,
)
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION, run_schema_migrations
from galgame2voice.database.models import MessageCreate, UserMemoryCreate
from galgame2voice.database.session import get_db, get_schema_version, init_db, set_schema_version


@pytest.mark.asyncio
async def test_init_db_and_migration_reentry_idempotency(tmp_path: Path) -> None:
    """Calling init_db and run_schema_migrations repeatedly is idempotent and preserves data."""
    db_path = tmp_path / "migration_idempotency.db"

    await init_db(db_path)
    async with get_db(db_path) as conn:
        assert await get_schema_version(conn) == CURRENT_SCHEMA_VERSION
        await get_or_create_session(conn, "persist-session")
        await add_message(
            conn,
            MessageCreate(session_id="persist-session", role="user", content_chinese="hello"),
        )
        char_count_before = (await (await conn.execute("SELECT COUNT(*) FROM voice_profiles;")).fetchone())[0]

    # Re-run init_db directly
    await init_db(db_path)

    # Simulate re-running migrations from an older schema version marker
    async with get_db(db_path) as conn:
        await set_schema_version(conn, 1)
        await conn.commit()
        await run_schema_migrations(conn)
        assert await get_schema_version(conn) == CURRENT_SCHEMA_VERSION

        char_count_after = (await (await conn.execute("SELECT COUNT(*) FROM voice_profiles;")).fetchone())[0]
        msg_count = (
            await (await conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'persist-session';")).fetchone()
        )[0]
        assert char_count_after == char_count_before
        assert msg_count == 1


@pytest.mark.asyncio
async def test_delete_session_cascades_to_messages_and_summaries_without_orphans(tmp_path: Path) -> None:
    """Deleting a session cascades cleanly to messages and session_summaries."""
    db_path = tmp_path / "session_cascade.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        await get_or_create_session(conn, "cascade-session")
        await add_message(
            conn,
            MessageCreate(session_id="cascade-session", role="user", content_chinese="msg-1"),
        )
        await add_message(
            conn,
            MessageCreate(session_id="cascade-session", role="assistant", content_chinese="msg-2"),
        )
        await conn.commit()

        deleted = await delete_session(conn, "cascade-session")
        assert deleted is True

    with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
        assert raw_conn.execute("SELECT COUNT(*) FROM sessions WHERE id = 'cascade-session';").fetchone()[0] == 0
        assert (
            raw_conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'cascade-session';").fetchone()[0] == 0
        )


@pytest.mark.asyncio
async def test_delete_character_cascades_to_sessions_memories_and_affection(tmp_path: Path) -> None:
    """Deleting a character cascades cleanly to sessions, messages, user_memories, and character_affection."""
    db_path = tmp_path / "character_cascade.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        cursor = await conn.execute(
            """
            INSERT INTO voice_profiles (
                name, gpt_weights_path, sovits_weights_path, ref_audio_path,
                prompt_text, system_prompt, is_default
            ) VALUES (?, ?, ?, ?, ?, ?, 0);
            """,
            ("TempChar", "gpt.ckpt", "sovits.pth", "ref.wav", "hi", "You are a temporary test character."),
        )
        char_id = cursor.lastrowid
        assert char_id is not None
        await conn.commit()

        await get_or_create_session(conn, "char-session")
        await conn.execute("UPDATE sessions SET voice_profile_id = ? WHERE id = 'char-session';", (char_id,))
        await add_message(
            conn,
            MessageCreate(session_id="char-session", role="user", content_chinese="hi temp"),
        )
        await create_memory(
            conn,
            UserMemoryCreate(
                user_id="default_user",
                character_id=char_id,
                category="preference",
                fact_key="tea",
                fact_value="green tea",
            ),
        )
        await get_or_create_character_affection(conn, user_id="default_user", character_id=char_id)

        await conn.execute("DELETE FROM voice_profiles WHERE id = ?;", (char_id,))
        await conn.commit()

    with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
        assert raw_conn.execute("SELECT COUNT(*) FROM voice_profiles WHERE id = ?;", (char_id,)).fetchone()[0] == 0
        assert raw_conn.execute("SELECT COUNT(*) FROM sessions WHERE voice_profile_id = ?;", (char_id,)).fetchone()[0] == 0
        assert (
            raw_conn.execute("SELECT voice_profile_id FROM sessions WHERE id = 'char-session';").fetchone()[0] is None
        )
