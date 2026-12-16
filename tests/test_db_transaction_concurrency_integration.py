"""Integration tests for SQLite WAL concurrency, rollback integrity, and nested transactions."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from pathlib import Path

import pytest

from galgame2voice.database.commit_hooks import after_commit
from galgame2voice.database.crud_modules.sessions import (
    add_message,
    count_session_messages,
    delete_session,
    fork_session,
    get_or_create_session,
    get_session,
    search_messages,
)
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, immediate_transaction, init_db


@pytest.mark.asyncio
async def test_wal_mode_concurrent_readers_and_writers(tmp_path: Path) -> None:
    """Concurrent readers and writers under WAL mode complete without lock errors."""
    db_path = tmp_path / "wal_concurrency.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        cursor = await conn.execute("PRAGMA journal_mode;")
        row = await cursor.fetchone()
        assert row is not None
        assert str(row[0]).lower() == "wal"
        await get_or_create_session(conn, "wal-session")

    num_writers = 8
    num_readers = 8

    async def writer(idx: int) -> None:
        async with get_db(db_path) as conn:
            async with immediate_transaction(conn):
                await add_message(
                    conn,
                    MessageCreate(
                        session_id="wal-session",
                        role="user",
                        content_chinese=f"concurrent-msg-{idx}",
                    ),
                )

    async def reader() -> int:
        async with get_db(db_path) as conn:
            return await count_session_messages(conn, "wal-session")

    tasks = [writer(i) for i in range(num_writers)] + [reader() for _ in range(num_readers)]
    results = await asyncio.gather(*tasks)

    read_counts = results[num_writers:]
    assert all(isinstance(c, int) and 0 <= c <= num_writers for c in read_counts)

    async with get_db(db_path) as conn:
        final_count = await count_session_messages(conn, "wal-session")
        assert final_count == num_writers


@pytest.mark.asyncio
async def test_failed_commit_rollback_leaves_zero_partial_rows(tmp_path: Path) -> None:
    """An exception inside immediate_transaction rolls back all writes and discards commit hooks."""
    db_path = tmp_path / "rollback_integrity.db"
    await init_db(db_path)

    hook_fired: list[str] = []

    with pytest.raises(RuntimeError, match="simulated failure"):
        async with get_db(db_path) as conn:
            async with immediate_transaction(conn):
                await get_or_create_session(conn, "rolled-back-session")
                await add_message(
                    conn,
                    MessageCreate(
                        session_id="rolled-back-session",
                        role="user",
                        content_chinese="should-not-persist",
                    ),
                )
                after_commit(conn, lambda: hook_fired.append("fired"))
                raise RuntimeError("simulated failure")

    assert hook_fired == []

    async with get_db(db_path) as conn:
        assert await get_session(conn, "rolled-back-session") is None
        assert await count_session_messages(conn, "rolled-back-session") == 0


@pytest.mark.asyncio
async def test_nested_transaction_savepoint_guards(tmp_path: Path) -> None:
    """Nested immediate_transaction uses savepoints: inner rollback preserves outer work, outer rollback reverts all."""
    db_path = tmp_path / "nested_tx.db"
    await init_db(db_path)

    # Case 1: Inner savepoint fails, outer catches and commits.
    async with get_db(db_path) as conn:
        async with immediate_transaction(conn):
            await get_or_create_session(conn, "outer-session")
            await add_message(
                conn,
                MessageCreate(session_id="outer-session", role="user", content_chinese="outer-msg"),
            )

            with pytest.raises(ValueError, match="inner abort"):
                async with immediate_transaction(conn):
                    await add_message(
                        conn,
                        MessageCreate(session_id="outer-session", role="assistant", content_chinese="inner-rolled-back"),
                    )
                    raise ValueError("inner abort")

    async with get_db(db_path) as conn:
        assert await count_session_messages(conn, "outer-session") == 1
        hits = await search_messages(conn, "inner-rolled-back")
        assert hits.get("total", len(hits.get("results", []))) == 0

    # Case 2: Inner savepoint succeeds, outer fails -> everything in outer+inner is rolled back.
    with pytest.raises(RuntimeError, match="outer abort"):
        async with get_db(db_path) as conn:
            async with immediate_transaction(conn):
                await get_or_create_session(conn, "outer-fail-session")
                async with immediate_transaction(conn):
                    await add_message(
                        conn,
                        MessageCreate(session_id="outer-fail-session", role="user", content_chinese="inner-then-outer-abort"),
                    )
                raise RuntimeError("outer abort")

    async with get_db(db_path) as conn:
        assert await get_session(conn, "outer-fail-session") is None
        assert await count_session_messages(conn, "outer-fail-session") == 0


@pytest.mark.asyncio
async def test_concurrent_session_fork_search_delete_consistency(tmp_path: Path) -> None:
    """Concurrent fork, search, and delete operations leave no orphan messages or inconsistent state."""
    db_path = tmp_path / "fork_search_delete.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        await get_or_create_session(conn, "src-session")
        for i in range(5):
            await add_message(
                conn,
                MessageCreate(
                    session_id="src-session",
                    role="user" if i % 2 == 0 else "assistant",
                    content_chinese=f"needle-topic message {i}",
                ),
            )

    async def do_fork() -> str:
        async with get_db(db_path) as conn:
            forked = await fork_session(conn, "src-session")
            return forked["session"]["id"]

    async def do_search() -> dict:
        async with get_db(db_path) as conn:
            return await search_messages(conn, "needle-topic")

    async def do_delete(target_id: str) -> bool:
        async with get_db(db_path) as conn:
            return await delete_session(conn, target_id)

    fork_id_1, fork_id_2, _, _ = await asyncio.gather(
        do_fork(),
        do_fork(),
        do_search(),
        do_search(),
    )

    # Delete one fork concurrently with another search
    _, hits = await asyncio.gather(
        do_delete(fork_id_1),
        do_search(),
    )
    assert isinstance(hits, dict)

    # Verify via direct sqlite3 inspection (wrapped in contextlib.closing) that no orphan messages exist
    with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
        orphan_count = raw_conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id NOT IN (SELECT id FROM sessions);"
        ).fetchone()[0]
        assert orphan_count == 0

    async with get_db(db_path) as conn:
        assert await get_session(conn, fork_id_1) is None
        assert await get_session(conn, fork_id_2) is not None
        assert await count_session_messages(conn, fork_id_2) == 5
