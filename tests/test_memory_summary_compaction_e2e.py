"""E2E tests for memory summary creation, layered formatting, and compaction bounds."""

from __future__ import annotations

import contextlib
import sqlite3

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import UserMemoryCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.memory_service import MemoryService


@pytest.fixture
async def memory_env(tmp_path):
    db = tmp_path / "memory_compaction_e2e.db"
    await init_db(db)
    async with get_db(db) as conn:
        profile = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="记忆测试角色",
                gpt_weights_path="models/g.ckpt",
                sovits_weights_path="models/s.pth",
                ref_audio_path="ref.wav",
                prompt_text="こんにちは",
                prompt_lang="ja",
            ),
        )
    svc = MemoryService(db_path=db)
    return db, profile.id, svc


@pytest.mark.asyncio
async def test_memory_creation_and_deduplication_on_update(memory_env):
    db, character_id, svc = memory_env

    saved_first = await svc.process_user_message(
        user_id="u_mem_1",
        character_id=character_id,
        message_text="我叫小雪，我喜欢抹茶拿铁。",
    )
    assert len(saved_first) >= 1

    saved_second = await svc.process_user_message(
        user_id="u_mem_1",
        character_id=character_id,
        message_text="其实我现在更喜欢乌龙茶，不喜欢抹茶拿铁了。",
    )
    assert isinstance(saved_second, list)

    async with get_db(db) as conn:
        rows = await crud.list_memories(conn, user_id="u_mem_1", character_id=character_id)
        keys = [r.fact_key for r in rows]
        assert len(keys) == len(set(keys))

    with contextlib.closing(sqlite3.connect(db)) as conn:
        db_count = conn.execute(
            "SELECT COUNT(*) FROM user_memories WHERE user_id = ? AND character_id = ?",
            ("u_mem_1", character_id),
        ).fetchone()[0]
        assert db_count == len(rows)


@pytest.mark.asyncio
async def test_memory_retrieval_and_compaction_bounds(memory_env):
    db, character_id, svc = memory_env

    async with get_db(db) as conn:
        for i in range(25):
            await crud.upsert_memory(
                conn,
                UserMemoryCreate(
                    user_id="u_mem_2",
                    character_id=character_id,
                    category="preference" if i % 2 == 0 else "event",
                    fact_key=f"fact_{i}",
                    fact_value=f"这是一条非常长的测试记忆内容编号{i:02d}_" + ("测试" * 30),
                    importance=5 if i < 3 else 2,
                ),
            )

    selected = await svc.retrieve_relevant_memories(
        user_id="u_mem_2",
        character_id=character_id,
        prompt="测试记忆",
        top_k=5,
    )
    assert len(selected) <= 5

    block = svc._format_memories_block(selected, max_chars=450)
    assert block is not None
    assert len(block) <= 450
    assert "【角色长程记忆（关于玩家的事实与约定）】" in block


@pytest.mark.asyncio
async def test_memory_prompt_block_sanitizes_and_compacts(memory_env):
    db, character_id, svc = memory_env

    async with get_db(db) as conn:
        m = await crud.upsert_memory(
            conn,
            UserMemoryCreate(
                user_id="u_mem_3",
                character_id=character_id,
                category="promise",
                fact_key="promise_1",
                fact_value="周末\u202e一起去\x00看电影",
                importance=5,
            ),
        )

    assert m is not None
    prompt_block = svc.format_memory_prompt_block(
        memories=[m],
        affection_info={"score": 35, "level": 3, "stage_name": "亲近"},
    )
    assert prompt_block is not None
    assert "\u202e" not in prompt_block
    assert "\x00" not in prompt_block
    assert "看电影" in prompt_block
