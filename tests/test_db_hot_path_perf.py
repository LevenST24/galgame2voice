"""Deterministic regression and performance contract tests for DB hot paths,
SQLite index utilization, orphan cache cleanup, chat context building,
affection query consolidation, and fallback master-key caching.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import aiosqlite
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud, session as db_session
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION, init_schema_and_seeds, run_schema_migrations
from galgame2voice.database.models import (
    CharacterAffectionUpdate,
    UserMemoryCreate,
    UserMemoryResponse,
)
from galgame2voice.database.session import get_db, init_db
from galgame2voice.security import crypto
from galgame2voice.services import audio_cleaner
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


async def _explain_plan(conn: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[str]:
    cursor = await conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)
    rows = await cursor.fetchall()
    return [str(row[3]) for row in rows]


class _CountingConnProxy:
    """Thin proxy around aiosqlite.Connection recording executed SQL statements."""

    def __init__(self, inner: aiosqlite.Connection) -> None:
        self._inner = inner
        self.executed_sql: list[str] = []

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def execute(self, sql: str, parameters=()):
        self.executed_sql.append(sql)
        return await self._inner.execute(sql, parameters)

    async def executemany(self, sql: str, parameters):
        self.executed_sql.append(sql)
        return await self._inner.executemany(sql, parameters)


# ---------------------------------------------------------------------------
# 1. SQLite Index Utilization & Schema Migration Hygiene
# ---------------------------------------------------------------------------

async def test_user_memories_composite_index_and_query_plan(tmp_path):
    """list_memories must use idx_user_memories_user_char_updated with zero TEMP B-TREE
    and still return legacy character_id IS NULL rows in updated_at DESC order."""
    db_path = tmp_path / "mem_plan.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        assert CURRENT_SCHEMA_VERSION == 7
        assert (await (await conn.execute("PRAGMA user_version;")).fetchone())[0] == 7

        idx_row = await (
            await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name='idx_user_memories_user_char_updated';"
            )
        ).fetchone()
        assert idx_row is not None

        # Verify v7 database upgrade adds the index without changing user_version.
        await conn.execute("DROP INDEX idx_user_memories_user_char_updated;")
        await conn.commit()
        await run_schema_migrations(conn)
        assert (await (await conn.execute("PRAGMA user_version;")).fetchone())[0] == 7
        idx_after = await (
            await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name='idx_user_memories_user_char_updated';"
            )
        ).fetchone()
        assert idx_after is not None

        # Seed rows for char=1, legacy char=NULL, and another char=2.
        await conn.execute(
            "INSERT INTO user_memories (user_id, character_id, category, fact_key, fact_value, updated_at) "
            "VALUES ('u1', 1, 'preference', 'like_tea', '绿茶', '2026-01-01 10:00:00');"
        )
        await conn.execute(
            "INSERT INTO user_memories (user_id, character_id, category, fact_key, fact_value, updated_at) "
            "VALUES ('u1', NULL, 'preference', 'like_legacy', '旧记忆', '2026-01-02 10:00:00');"
        )
        await conn.execute(
            "INSERT INTO user_memories (user_id, character_id, category, fact_key, fact_value, updated_at) "
            "VALUES ('u1', 1, 'nickname', 'player_name', '昂晴', '2026-01-03 10:00:00');"
        )
        await conn.execute(
            "INSERT INTO user_memories (user_id, character_id, category, fact_key, fact_value, updated_at) "
            "VALUES ('u1', 2, 'preference', 'like_other', '其他角色', '2026-01-04 10:00:00');"
        )
        await conn.commit()

        # Capture the exact SQL executed by list_memories and verify its EXPLAIN QUERY PLAN.
        proxy = _CountingConnProxy(conn)
        mems = await crud.list_memories(proxy, user_id="u1", character_id=1, limit=10)
        assert [m.fact_key for m in mems] == ["player_name", "like_legacy", "like_tea"]
        assert len(proxy.executed_sql) == 1

        plan = await _explain_plan(conn, proxy.executed_sql[0], ("u1", 1, "u1", 10))
        plan_text = "\n".join(plan)
        assert "idx_user_memories_user_char_updated" in plan_text
        assert "TEMP B-TREE" not in plan_text

        # Category-filtered list_memories also uses the composite index with zero TEMP B-TREE.
        proxy.executed_sql.clear()
        cat_mems = await crud.list_memories(proxy, user_id="u1", character_id=1, category="preference", limit=5)
        assert [m.fact_key for m in cat_mems] == ["like_legacy", "like_tea"]
        cat_plan = await _explain_plan(
            conn, proxy.executed_sql[0], ("u1", 1, "preference", "u1", "preference", 5)
        )
        cat_plan_text = "\n".join(cat_plan)
        assert "idx_user_memories_user_char_updated" in cat_plan_text
        assert "TEMP B-TREE" not in cat_plan_text


async def test_tts_cache_lru_query_uses_last_accessed_index(tmp_path):
    """_clean_lru_cache_from_db must query tts_cache_entries via idx_tts_cache_last_accessed
    instead of falling back to a full table scan."""
    db_path = tmp_path / "tts_plan.db"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    await init_db(db_path)

    async with get_db(db_path) as conn:
        proxy = _CountingConnProxy(conn)
        await audio_cleaner._clean_lru_cache_from_db(proxy, cache_dir, time.time() - 86400)
        select_sqls = [sql for sql in proxy.executed_sql if "SELECT" in sql.upper() and "tts_cache_entries" in sql]
        assert len(select_sqls) == 1

        plan = await _explain_plan(conn, select_sqls[0], ("2026-01-01 00:00:00",))
        plan_text = "\n".join(plan)
        assert "idx_tts_cache_last_accessed" in plan_text
        assert "SCAN tts_cache_entries" not in plan_text


async def test_migrations_avoid_redundant_pragma_table_info_calls(tmp_path):
    """init_schema_and_seeds should inspect PRAGMA table_info at most once per table."""
    db_path = tmp_path / "pragma_once.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        proxy = _CountingConnProxy(conn)
        await init_schema_and_seeds(proxy)

    pragma_tables = [
        sql.strip()
        for sql in proxy.executed_sql
        if sql.strip().upper().startswith("PRAGMA TABLE_INFO(")
    ]
    assert pragma_tables, "Expected PRAGMA table_info checks during startup"
    assert len(pragma_tables) == len(set(pragma_tables)), (
        f"Duplicate PRAGMA table_info calls detected: {pragma_tables}"
    )


# ---------------------------------------------------------------------------
# 2. Broken Orphan Cache Cleanup Regression (_purge_unlinked_cache_entries)
# ---------------------------------------------------------------------------

async def test_purge_unlinked_cache_entries_deletes_orphan_rows_without_error(tmp_path):
    """Regression: _purge_unlinked_cache_entries previously referenced non-existent
    column `audio_filename`, raising sqlite3.OperationalError on every orphan purge."""
    db_path = tmp_path / "orphan_purge.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        for key in ("orphan_1", "orphan_2", "keep_active"):
            await crud.upsert_tts_cache_entry(
                conn,
                cache_key=key,
                text=key,
                clean_text=key,
                voice_profile_id=1,
                params_hash="h",
                file_path=str(tmp_path / f"{key}.wav"),
                file_size=128,
                duration_ms=500,
            )

        # Empty list is a clean no-op.
        await audio_cleaner._purge_unlinked_cache_entries(conn, [])

        # Purging orphan keys deletes exactly those rows with no OperationalError.
        await audio_cleaner._purge_unlinked_cache_entries(conn, ["orphan_1", "orphan_2"])
        remaining = [
            row[0]
            for row in await (
                await conn.execute("SELECT cache_key FROM tts_cache_entries ORDER BY cache_key;")
            ).fetchall()
        ]
        assert remaining == ["keep_active"]


# ---------------------------------------------------------------------------
# 3. Session get_db() Overhead Reduction & Directory Cache Recovery
# ---------------------------------------------------------------------------

async def test_get_db_caches_parent_dir_and_skips_redundant_thread_hops(tmp_path, monkeypatch):
    """Repeated get_db() calls skip os.makedirs and redundant asyncio.to_thread hops,
    and automatically recover if a cached parent directory is later deleted."""
    db_dir = tmp_path / "nested_db_dir"
    db_path = db_dir / "app.db"
    db_session._ensured_parent_dirs.clear()
    db_session._wal_confirmed_paths.clear()

    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def tracking_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(db_session.asyncio, "to_thread", tracking_to_thread)

    async with get_db(db_path) as conn:
        assert (await (await conn.execute("PRAGMA journal_mode;")).fetchone())[0].lower() == "wal"
    assert to_thread_calls == ["makedirs"]

    to_thread_calls.clear()
    for _ in range(3):
        async with get_db(db_path) as conn:
            assert (await (await conn.execute("SELECT 1;")).fetchone())[0] == 1
    assert to_thread_calls == []

    # Simulate parent directory removal while cached; get_db must recreate it and succeed.
    for child in db_dir.iterdir():
        child.unlink()
    db_dir.rmdir()
    assert not db_dir.exists()

    async with get_db(db_path) as conn:
        assert (await (await conn.execute("SELECT 1;")).fetchone())[0] == 1
    assert db_dir.is_dir()


# ---------------------------------------------------------------------------
# 4. Memory Scoring Correctness, Hoisting & Single-Connection Retrieval
# ---------------------------------------------------------------------------

def test_score_candidate_memories_hoists_prompt_and_matches_overlap_contract():
    """_score_candidate_memories must match per-item _calculate_overlap_score across
    CJK, mixed-case ASCII, key-stem matches, long prompts, and empty prompts."""
    svc = MemoryService()
    now = datetime.now(timezone.utc)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    candidates = [
        UserMemoryResponse(
            id=i + 1,
            user_id="u1",
            character_id=1,
            category="preference" if i % 2 == 0 else "taboo",
            fact_key=f"like_item_{i}" if i % 2 == 0 else f"dislike_item_{i}",
            fact_value=f"事物{i}",
            confidence=0.9,
            updated_at=now_str,
        )
        for i in range(197)
    ] + [
        UserMemoryResponse(
            id=198, user_id="u1", character_id=1, category="preference",
            fact_key="like_coffee", fact_value="Latte Coffee", confidence=0.95, updated_at=now_str,
        ),
        UserMemoryResponse(
            id=199, user_id="u1", character_id=1, category="taboo",
            fact_key="dislike_猫", fact_value="猫咪掉毛", confidence=0.95, updated_at=now_str,
        ),
        UserMemoryResponse(
            id=200, user_id="u1", character_id=1, category="preference",
            fact_key="like_matcha", fact_value="抹茶芭菲", confidence=0.9, updated_at=now_str,
        ),
    ]

    prompt = "我想喝 LATTE COFFEE，顺便问下你喜欢猫吗？" + ("无关填充" * 1200)
    passed_prepared = 0
    original_overlap = svc._calculate_overlap_score

    def spy_overlap(*args, **kwargs):
        nonlocal passed_prepared
        if kwargs.get("_prompt_lower") is not None and kwargs.get("_prompt_chars") is not None:
            passed_prepared += 1
        return original_overlap(*args, **kwargs)

    svc._calculate_overlap_score = spy_overlap  # type: ignore[method-assign]
    scored = svc._score_candidate_memories(candidates, prompt, now.timestamp())

    assert passed_prepared == len(candidates)
    assert len(scored) == len(candidates)
    # Exact substring match (case-insensitive) ranks #1, key-stem match (0.8) ranks #2.
    assert scored[0][1].fact_key == "like_coffee"
    assert scored[1][1].fact_key == "dislike_猫"

    # Verify every candidate's composite score matches direct _calculate_overlap_score.
    for score, mem in scored[:10]:
        direct_overlap = original_overlap(prompt, mem.fact_value, mem.fact_key)
        expected = (0.5 * direct_overlap) + (0.3 * 1.0) + (0.2 * mem.confidence)
        assert score == pytest.approx(expected, abs=1e-4)

    # Empty prompt produces zero overlap cleanly without calling _calculate_overlap_score.
    passed_prepared = 0
    empty_scored = svc._score_candidate_memories(candidates[:5], "", now.timestamp())
    assert passed_prepared == 0
    for score, mem in empty_scored:
        assert score == pytest.approx(0.3 * 1.0 + 0.2 * mem.confidence, abs=1e-4)


async def test_retrieve_relevant_memories_uses_single_db_connection_and_records_recall(tmp_path, monkeypatch):
    """When conn is omitted, retrieve_relevant_memories opens one connection for both
    loading and batched recall recording, and updates recall_count synchronously."""
    db_path = tmp_path / "mem_single_conn.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        for key, val in (("like_cat", "猫"), ("like_tea", "绿茶"), ("like_game", "游戏")):
            await crud.upsert_memory(
                conn,
                UserMemoryCreate(
                    user_id="u_mem", character_id=1, category="preference",
                    fact_key=key, fact_value=val,
                ),
            )

    from galgame2voice.services import memory_service as mem_mod

    open_count = 0
    real_get_db = mem_mod.get_db

    def counting_get_db(*args, **kwargs):
        nonlocal open_count
        open_count += 1
        return real_get_db(*args, **kwargs)

    monkeypatch.setattr(mem_mod, "get_db", counting_get_db)

    svc = MemoryService(db_path=db_path)
    recalled = await svc.retrieve_relevant_memories(
        user_id="u_mem", character_id=1, prompt="我喜欢猫和绿茶", top_k=3
    )
    assert len(recalled) == 3
    assert open_count == 1

    async with real_get_db(db_path) as conn:
        for mem in recalled:
            row = await crud.get_memory(conn, mem.id)
            assert row is not None and row.recall_count == 1 and row.last_recalled_at is not None


# ---------------------------------------------------------------------------
# 5. Chat Turn Critical Path & Affection Query Consolidation
# ---------------------------------------------------------------------------

async def test_chat_turn_avoids_duplicate_settings_and_bg_affection_and_offloads_acting_menu(
    tmp_path, monkeypatch
):
    """stream_chat must load settings_raw only once per turn, never spawn a redundant
    background affection init task, and run _build_acting_menu off the event-loop thread."""
    db_path = tmp_path / "chat_hot.db"
    await init_db(db_path)

    reply_payload = json.dumps({"chinese": "你好呀。", "japanese": ""}, ensure_ascii=False)

    async def fake_stream_chat(*args, **kwargs):
        yield reply_payload

    fake_adapter = SimpleNamespace(stream_chat=fake_stream_chat, api_key="synthetic")
    monkeypatch.setattr(
        "galgame2voice.services.chat_service.get_llm_adapter",
        lambda provider, allow_private=False: fake_adapter,
    )

    settings_reads = 0
    real_get_settings_raw = crud.get_settings_raw

    async def counting_get_settings_raw(conn):
        nonlocal settings_reads
        settings_reads += 1
        return await real_get_settings_raw(conn)

    affection_inits = 0
    real_get_or_create_aff = crud.get_or_create_character_affection

    async def counting_get_or_create_aff(conn, user_id="default_user", character_id=1):
        nonlocal affection_inits
        affection_inits += 1
        return await real_get_or_create_aff(conn, user_id=user_id, character_id=character_id)

    event_loop_thread = threading.get_ident()
    menu_threads: list[int] = []

    def tracking_build_acting_menu(name, outfit=None):
        menu_threads.append(threading.get_ident())
        return None

    monkeypatch.setattr(crud, "get_settings_raw", counting_get_settings_raw)
    monkeypatch.setattr(crud, "get_or_create_character_affection", counting_get_or_create_aff)
    monkeypatch.setattr(context_builder, "_build_acting_menu", tracking_build_acting_menu)

    service = ChatService(db_path=db_path)
    service._extract_memory_safe = lambda *a, **k: asyncio.sleep(0)  # type: ignore[method-assign]
    try:
        events = [event async for event in service.stream_chat("今天天气不错", session_id="perf-sess")]
        await service.aclose()
    finally:
        await service.aclose()

    assert events[-1]["event"] == "done"
    assert settings_reads == 1, f"Expected 1 get_settings_raw call per turn, got {settings_reads}"
    assert affection_inits == 1, f"Expected 1 get_or_create_character_affection call (no bg duplicate), got {affection_inits}"
    assert menu_threads and all(tid != event_loop_thread for tid in menu_threads), (
        "_build_acting_menu must run in a worker thread via asyncio.to_thread"
    )


async def test_build_chat_context_skips_settings_query_when_prefetched_or_overridden(tmp_path, monkeypatch):
    """build_chat_context skips crud.get_settings_raw when db_settings or max_history_override is supplied."""
    db_path = tmp_path / "ctx_settings.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        prefetched = await crud.get_settings_raw(conn)

        reads = 0
        real_get_settings_raw = crud.get_settings_raw

        async def counting_get_settings_raw(c):
            nonlocal reads
            reads += 1
            return await real_get_settings_raw(c)

        monkeypatch.setattr(crud, "get_settings_raw", counting_get_settings_raw)
        monkeypatch.setattr(context_builder, "_build_acting_menu", lambda name, outfit=None: None)
        sm = SessionManager(db_path=db_path)

        await context_builder.build_chat_context(
            conn=conn,
            session_id="ctx-1",
            user_prompt="你好",
            session_manager=sm,
            memory_service=None,
            db_settings=prefetched,
        )
        assert reads == 0

        await context_builder.build_chat_context(
            conn=conn,
            session_id="ctx-2",
            user_prompt="你好",
            session_manager=sm,
            memory_service=None,
            max_history_override=6,
        )
        assert reads == 0


async def test_affection_turn_and_crud_minimize_queries_per_turn(tmp_path, monkeypatch):
    """handle_turn_affection on an existing row should execute 1 SELECT + 1 UPDATE
    even when unlocking milestone and easter-egg dialogues."""
    db_path = tmp_path / "aff_perf.db"
    await init_db(db_path)

    # Seed existing row at score 18 so next turn levels up to Lv2 and unlocks milestones + easter egg.
    async with get_db(db_path) as conn:
        await crud.update_character_affection(
            conn, "u_fast", 1, CharacterAffectionUpdate(affection_score=18)
        )

    from galgame2voice.services import affection_service as aff_mod

    proxies: list[_CountingConnProxy] = []
    real_get_db = aff_mod.get_db

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def spying_get_db(*args, **kwargs):
        async with real_get_db(*args, **kwargs) as conn:
            proxy = _CountingConnProxy(conn)
            proxies.append(proxy)
            yield proxy

    monkeypatch.setattr(aff_mod, "get_db", spying_get_db)

    svc = AffectionService(db_path=db_path)
    result = await svc.handle_turn_affection(
        user_id="u_fast",
        character_id=1,
        user_text="枣子姐真可爱！",
        assistant_text="哼！",
        character_name="四季夏目",
    )

    assert result["score"] == 21
    assert result["level"] == 2
    assert result["level_up"] is True
    assert result["easter_egg"] is not None
    assert result["easter_egg"]["id"] == "easter_egg_zaozi"
    assert result["unlocked_count"] == 3  # milestone_lv1, milestone_lv2, easter_egg_zaozi

    assert len(proxies) == 1
    aff_sqls = [s.strip().upper() for s in proxies[0].executed_sql if "character_affection" in s.lower()]
    selects = [s for s in aff_sqls if s.startswith("SELECT")]
    updates = [s for s in aff_sqls if s.startswith("UPDATE")]
    assert len(selects) == 1, f"Expected 1 SELECT on character_affection, got {len(selects)}: {aff_sqls}"
    assert len(updates) == 1, f"Expected 1 UPDATE on character_affection, got {len(updates)}: {aff_sqls}"

    # Also verify crud.increment_affection and crud.update_character_affection directly on existing row.
    async with real_get_db(db_path) as conn:
        proxy = _CountingConnProxy(conn)
        updated, gain, _ = await crud.increment_affection(proxy, "u_fast", 1, delta_points=2)
        assert gain == 2 and updated.affection_score == 23
        inc_sqls = [s.strip().upper() for s in proxy.executed_sql if "character_affection" in s.lower()]
        assert sum(1 for s in inc_sqls if s.startswith("SELECT")) == 1
        assert sum(1 for s in inc_sqls if s.startswith("UPDATE")) == 1

        proxy.executed_sql.clear()
        nick_updated = await crud.update_character_affection(
            proxy, "u_fast", 1, CharacterAffectionUpdate(custom_nickname="昂晴")
        )
        assert nick_updated is not None and nick_updated.custom_nickname == "昂晴"
        upd_sqls = [s.strip().upper() for s in proxy.executed_sql if "character_affection" in s.lower()]
        assert sum(1 for s in upd_sqls if s.startswith("SELECT")) == 0
        assert sum(1 for s in upd_sqls if s.startswith("UPDATE")) == 1


# ---------------------------------------------------------------------------
# 6. Non-DPAPI Master Key Caching & Invalidation
# ---------------------------------------------------------------------------

def test_fallback_master_key_cache_hits_and_invalidates_on_change_or_delete(tmp_path, monkeypatch):
    """_get_fallback_key caches the 32-byte key keyed by path + stat metadata,
    avoids repeated disk reads, and invalidates immediately on delete or replacement."""
    monkeypatch.setattr(crypto, "_HAS_DPAPI", False)
    monkeypatch.delenv("GALGAME2VOICE_SECRET_KEY", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_MASTER_KEY", raising=False)
    monkeypatch.setenv("DATA_DIR_NAME", str(tmp_path))
    get_settings.cache_clear()
    with crypto._FALLBACK_KEY_CACHE_LOCK:
        crypto._FALLBACK_KEY_CACHE.clear()

    try:
        key_path = get_settings().data_dir / ".master_key"
        key_a = b"A" * 32
        key_b = b"B" * 32
        key_path.write_bytes(key_a)

        read_count = 0
        real_read_bytes = Path.read_bytes

        def counting_read_bytes(self):
            nonlocal read_count
            if self == key_path:
                read_count += 1
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)

        token_a = crypto.encrypt_secret("secret-alpha")
        assert read_count == 1

        # Subsequent encrypt/decrypt calls hit the in-memory cache with zero disk reads.
        for _ in range(5):
            assert crypto.decrypt_secret(token_a) == "secret-alpha"
            _ = crypto.encrypt_secret("secret-beta")
        assert read_count == 1

        # Deleting the key file invalidates immediately — must raise MasterKeyError, not serve stale cache.
        key_path.unlink()
        with pytest.raises(crypto.MasterKeyError, match="missing"):
            crypto.decrypt_secret(token_a)

        # Writing a brand-new key file triggers a fresh disk read and uses the new key.
        key_path.write_bytes(key_b)
        token_b = crypto.encrypt_secret("secret-gamma")
        assert read_count == 2
        assert crypto.decrypt_secret(token_b) == "secret-gamma"
        # Old ciphertext encrypted with key_a can no longer be decrypted with key_b.
        assert crypto.decrypt_secret(token_a) == ""

        # In-place modification with updated mtime also invalidates immediately.
        key_path.write_bytes(key_a)
        st = key_path.stat()
        os.utime(key_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        assert crypto.decrypt_secret(token_a) == "secret-alpha"
        assert read_count == 3
    finally:
        get_settings.cache_clear()
        with crypto._FALLBACK_KEY_CACHE_LOCK:
            crypto._FALLBACK_KEY_CACHE.clear()
