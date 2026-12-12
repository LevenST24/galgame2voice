"""Within one message, a later statement about the same thing replaces the earlier one,
so the character remembers what the player said last."""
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


@pytest.mark.parametrize(("text", "expected"), [
    ("以前我讨厌香菜，现在我喜欢香菜。", ("like_香菜", "香菜")),
    ("以前我喜欢香菜，现在我讨厌香菜。", ("dislike_香菜", "香菜")),
    ("我叫小明，不对不对，叫我阿明就好。", ("player_name", "阿明")),
], ids=["later-like", "later-dislike", "corrected-name"])
async def test_later_statement_replaces_earlier_one(service, isolate_test_database, text, expected):
    await service.process_user_message("default_user", 1, text)
    async with get_db(isolate_test_database) as conn:
        rows = await crud.list_character_memories(conn, "default_user", 1)
    assert sorted((m.fact_key, m.fact_value) for m in rows) == [expected]


def test_rejected_nickname_is_still_skipped(service):
    facts = service.extract_facts_heuristic("别叫我笨蛋，我叫昂晴。")
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("player_name", "昂晴")]


def test_two_different_likes_are_both_kept(service):
    facts = service.extract_facts_heuristic("我喜欢猫，我最喜欢狗。")
    assert sorted(f["fact_key"] for f in facts) == ["like_狗", "like_猫"]


def test_facts_follow_the_order_they_were_said(service):
    facts = service.extract_facts_heuristic("我讨厌下雨天。我喜欢晴天。我叫阿明。")
    assert [f["fact_key"] for f in facts] == ["dislike_下雨天", "like_晴天", "player_name"]


def test_one_pattern_is_capped(service):
    text = "，".join(f"我喜欢东西{i}" for i in range(20))
    assert len(service.extract_facts_heuristic(text)) == 5
