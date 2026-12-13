"""The player takes back a like (我已经不喜欢猫了, 我不再喜欢猫了), and the character keeps up."""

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


async def _facts(db_path) -> dict[str, str]:
    async with get_db(db_path) as conn:
        return {m.fact_key: m.fact_value for m in await crud.list_memories(conn, user_id="u1", character_id=1)}


@pytest.mark.parametrize("taken_back", [
    "我已经不喜欢猫了",
    "我不再喜欢猫了",
    "我再也不喜欢猫了",
    "我已经不再喜欢猫了",
    "我已经讨厌猫了",
])
async def test_no_longer_liking_replaces_the_like(memory_service, isolate_test_database, taken_back):
    await memory_service.process_user_message("u1", 1, "我喜欢猫")
    await memory_service.process_user_message("u1", 1, taken_back)
    assert await _facts(isolate_test_database) == {"dislike_猫": "猫"}

    recalled = await memory_service.retrieve_relevant_memories("u1", 1, "猫好可爱")
    block = memory_service.format_memory_prompt_block(recalled)
    assert "玩家忌口/讨厌：猫" in block
    assert "玩家喜好" not in block


def test_no_longer_also_reads_with_love_to():
    facts = MemoryService(":memory:").extract_facts_heuristic("我不再爱吃草莓了")
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("dislike_吃草莓", "吃草莓")]


@pytest.mark.parametrize("text", [
    "我不再讨厌香菜了",  # stops disliking, which says no like either
    "我已经不喜欢了",  # names nothing
    "我已经喜欢上你了",  # said to the character
    "我可能不再喜欢猫",  # a hedge stays out
    "我不是不喜欢猫",
])
def test_no_longer_wording_states_nothing_without_a_thing(text):
    assert MemoryService(":memory:").extract_facts_heuristic(text) == []
