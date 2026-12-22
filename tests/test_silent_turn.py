"""A silent turn hands the word to the character instead of leaving both waiting."""

import pytest

from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.silent_turn import build_silent_turn_hint
from galgame2voice.services.chat_service import ChatService


@pytest.mark.parametrize("prompt", ["……", "…", " …… ", "……\n……"])
def test_silence_is_recognised(prompt):
    assert "由你接着说" in build_silent_turn_hint(prompt, opening=False)


@pytest.mark.parametrize("prompt", ["", "  ", "……嗯", "好吧……", "...?", "你说呢"])
def test_words_are_not_silence(prompt):
    assert build_silent_turn_hint(prompt, opening=False) is None


async def test_the_character_opens_a_new_chat_and_continues_a_running_one(temp_db_path):
    service = ChatService(db_path=temp_db_path)
    async with get_db(temp_db_path) as conn:
        async def system(prompt: str) -> str:
            return (await service._prepare_messages(conn, "s", prompt, "夏目"))[0].content

        assert "由你先开口" in await system("……")
        await conn.execute("INSERT INTO sessions(id) VALUES('s')")
        for role, text in (("user", "……"), ("assistant", "今天来得真早")):
            await conn.execute(
                "INSERT INTO messages(session_id, role, content_chinese) VALUES('s', ?, ?)", (role, text))
        assert "由你接着说" in await system("……")
        assert "【玩家没有说话】" not in await system("早")
        await conn.execute("UPDATE messages SET created_at = datetime('now', '-5 hours')")
        back = await system("……")
        assert "玩家隔了一阵刚回来" in back and "由你接着说" not in back
