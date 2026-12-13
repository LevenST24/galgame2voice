"""A later like/dislike replaces the opposite one even when only one of them names the verb."""

from contextlib import closing
import sqlite3

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.memory_service import MemoryService


@pytest.fixture
def memory_service(isolate_test_database):
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, is_default) "
            "VALUES (1, 'default_char', 'default.ckpt', 'default.pth', 'default.wav', 'テスト', 1);"
        )
    return MemoryService(db_path=isolate_test_database)


@pytest.mark.parametrize("first, second, expected", [
    ("我爱吃草莓", "我讨厌草莓", {"dislike_草莓"}),
    ("我爱吃香菜", "我对香菜过敏", {"dislike_香菜"}),
    ("我讨厌吃青椒", "我现在喜欢青椒了", {"like_青椒"}),
    ("我不喜欢猫", "我最喜欢看猫", {"like_看猫"}),
    ("我喜欢吃鱼", "我讨厌看鱼", {"like_吃鱼", "dislike_看鱼"}),
])
async def test_a_new_preference_replaces_the_opposite_one_across_verb_forms(
    memory_service, isolate_test_database, first, second, expected
):
    await memory_service.process_user_message("u1", 1, first)
    await memory_service.process_user_message("u1", 1, second)
    async with get_db(isolate_test_database) as conn:
        keys = {m.fact_key for m in await crud.list_memories(conn, user_id="u1", character_id=1)}
    assert keys == expected
