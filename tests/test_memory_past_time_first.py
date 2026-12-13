"""A past-time word said before 我 (以前我…, 小时候我…) is the same past statement as 我以前…,
so the character does not remember it as how the player is now."""
from contextlib import closing
import sqlite3

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.memory_service import MemoryService


@pytest.fixture
def service(isolate_test_database):
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO voice_profiles (id, name, ref_audio_path, prompt_text) VALUES (1, '夏目', 'a.wav', 't')")
    return MemoryService(db_path=isolate_test_database)


@pytest.mark.parametrize(("past_after_wo", "past_before_wo"), [
    ("我以前是老师，现在退休了。", "以前我是老师，现在退休了。"),
    ("我以前喜欢猫，现在不喜欢了。", "以前我喜欢猫，现在不喜欢了。"),
    ("我小时候讨厌青椒，现在能吃了。", "小时候我讨厌青椒，现在能吃了。"),
], ids=["occupation", "like", "dislike"])
async def test_past_statement_is_not_remembered_whatever_the_word_order(
    service, isolate_test_database, past_after_wo, past_before_wo
):
    await service.process_user_message("default_user", 1, past_after_wo)
    async with get_db(isolate_test_database) as conn:
        assert await crud.list_character_memories(conn, "default_user", 1) == []

    await service.process_user_message("default_user", 1, past_before_wo)
    async with get_db(isolate_test_database) as conn:
        rows = await crud.list_character_memories(conn, "default_user", 1)
    assert [(m.category, m.fact_value) for m in rows] == []
