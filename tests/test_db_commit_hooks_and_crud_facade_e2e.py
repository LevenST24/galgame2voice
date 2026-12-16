"""E2E tests for galgame2voice.database.commit_hooks and crud facade parity."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from galgame2voice.database import commit_hooks, crud
from galgame2voice.database.crud_modules import (
    memory_affection,
    providers,
    sessions,
    settings_cache,
    voice_profiles,
)
from galgame2voice.database import migrations


def test_after_commit_requires_active_immediate_transaction() -> None:
    async def _run() -> None:
        conn = SimpleNamespace(_imm_tx_lock_owner=None, _imm_tx_depth=0)
        with pytest.raises(RuntimeError, match="immediate transaction"):
            commit_hooks.after_commit(conn, lambda: None)

        conn._imm_tx_lock_owner = asyncio.current_task()
        conn._imm_tx_depth = 0
        with pytest.raises(RuntimeError, match="immediate transaction"):
            commit_hooks.after_commit(conn, lambda: None)

    asyncio.run(_run())


def test_commit_hooks_ordering_dedup_exception_isolation_and_rollback() -> None:
    async def _run() -> None:
        conn = SimpleNamespace(_imm_tx_lock_owner=asyncio.current_task(), _imm_tx_depth=1)
        events: list[str] = []

        commit_hooks.after_commit(conn, lambda: events.append("first"))
        commit_hooks.after_commit(conn, lambda: events.append("dedup-1"), key="k1")
        commit_hooks.after_commit(conn, lambda: events.append("dedup-2"), key="k1")

        mark = commit_hooks.callback_mark(conn)
        commit_hooks.after_commit(conn, lambda: events.append("rolled-back"))
        commit_hooks.discard_callbacks(conn, mark)

        def _boom() -> None:
            events.append("boom")
            raise RuntimeError("notification failure")

        commit_hooks.after_commit(conn, _boom)
        commit_hooks.after_commit(conn, lambda: events.append("last"))

        commit_hooks.notify_committed(conn)
        assert events == ["first", "dedup-1", "boom", "last"]

        # Second notify_committed should be a no-op because callbacks were cleared.
        commit_hooks.notify_committed(conn)
        assert events == ["first", "dedup-1", "boom", "last"]

    asyncio.run(_run())


def test_crud_facade_reexport_parity() -> None:
    for symbol in crud.__all__:
        assert hasattr(crud, symbol), f"Missing re-exported symbol: {symbol}"

    assert crud.get_settings is settings_cache.get_settings
    assert crud.create_provider is providers.create_provider
    assert crud.get_or_create_session is sessions.get_or_create_session
    assert crud.SessionDeletedError is sessions.SessionDeletedError
    assert crud.create_memory is memory_affection.create_memory
    assert crud.create_voice_profile is voice_profiles.create_voice_profile
    assert crud.run_schema_migrations is migrations.run_schema_migrations
    assert crud.CURRENT_SCHEMA_VERSION == migrations.CURRENT_SCHEMA_VERSION
