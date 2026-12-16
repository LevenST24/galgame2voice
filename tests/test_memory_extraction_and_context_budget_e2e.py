"""
E2E integration tests for MemoryService extraction/dedup and context_builder budget truncation.
"""

from __future__ import annotations

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


@pytest.fixture
def memory_service(isolate_test_database):
    return MemoryService(db_path=isolate_test_database)


@pytest.fixture
def session_manager(isolate_test_database):
    return SessionManager(db_path=isolate_test_database)


class TestMemoryExtractionAndContextBudgetE2E:
    async def test_memory_extraction_and_dedup_e2e(self, memory_service: MemoryService):
        """Extracting facts and then updating/contradicting them deduplicates in SQLite."""
        user_id = "e2e_mem_user"
        char_id = 1

        await memory_service.process_user_message(
            user_id=user_id,
            character_id=char_id,
            message_text="我叫小明，我喜欢喝咖啡",
        )
        await memory_service.process_user_message(
            user_id=user_id,
            character_id=char_id,
            message_text="叫我阿明就好，其实我讨厌喝咖啡",
        )

        async with get_db(memory_service.db_path) as conn:
            memories = await crud.list_memories(conn, user_id=user_id, character_id=char_id)

        by_key = {m.fact_key: m.fact_value for m in memories}
        assert by_key.get("player_name") == "阿明"
        assert "dislike_喝咖啡" in by_key
        assert "like_喝咖啡" not in by_key

    async def test_context_budget_truncation_preserves_system_and_recent_turns_e2e(
        self,
        isolate_test_database,
        memory_service: MemoryService,
        session_manager: SessionManager,
    ):
        """build_chat_context truncates old turns to max_history_override while keeping system & recent turns."""
        user_id = "default_user"
        char_id = None
        session_id = "e2e_ctx_session"

        await memory_service.process_user_message(
            user_id=user_id,
            character_id=char_id,
            message_text="我喜欢抹茶",
        )

        for i in range(5):
            await session_manager.add_turn(session_id, "user", f"旧消息用户_{i}")
            await session_manager.add_turn(session_id, "assistant", f"旧消息助手_{i}")

        async with get_db(isolate_test_database) as conn:
            ctx = await build_chat_context(
                conn=conn,
                session_id=session_id,
                user_prompt="你还记得我喜欢什么吗？",
                session_manager=session_manager,
                memory_service=memory_service,
                character_name="夏目",
                max_history_override=4,
            )

        assert ctx[0].role == "system"
        assert "抹茶" in ctx[0].content
        assert ctx[-1].role == "user"
        assert ctx[-1].content == "你还记得我喜欢什么吗？"

        # 1 system + 4 history + 1 current user = 6 messages
        assert len(ctx) == 6
        history_contents = [m.content for m in ctx[1:-1]]
        assert all("旧消息用户_0" not in c for c in history_contents)
        assert any("旧消息助手_4" in c for c in history_contents)
