"""A new chat with the same character can pick up what was said at the end of the last one."""

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_service import ChatService

LAST_WORDS = "明天面试完再告诉你结果"


async def _profile(conn, name: str) -> int:
    cursor = await conn.execute(
        "INSERT INTO voice_profiles(name, system_prompt, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)"
        " VALUES(?, '你是{character_name}', '', '', '', '')", (name,))
    return cursor.lastrowid


async def _say(conn, sid: str, role: str, text: str, at: str = "2026-12-01 12:00:00") -> None:
    await conn.execute(
        "INSERT INTO messages(session_id, role, content_chinese, created_at) VALUES(?,?,?,?)", (sid, role, text, at))


async def _chat(conn, sid: str, profile: int, *said: str, user: str = "", channel: str = "web") -> None:
    await conn.execute(
        "INSERT INTO sessions(id, voice_profile_id, user_id, channel) VALUES(?,?,?,?)", (sid, profile, user, channel))
    for i, text in enumerate(said):
        await _say(conn, sid, "assistant" if i % 2 else "user", text)


async def _system(db_path, conn, sid: str, *, prompt: str = "我回来了", cloud: bool = True, offset=480) -> str:
    session = await crud.get_session(conn, sid)
    profile = await crud.get_voice_profile(conn, session.voice_profile_id)
    messages = await ChatService(db_path=db_path)._prepare_messages(
        conn, sid, prompt, profile.name, active_profile=profile, session=session,
        recall_earlier=cloud, utc_offset_minutes=offset)
    return messages[0].content


async def test_a_new_chat_opens_knowing_how_the_last_one_ended(temp_db_path):
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        await _chat(conn, "older", natsume, "更早的一次聊天", "嗯")
        await _chat(conn, "last", natsume, LAST_WORDS, "加油，我等你")
        await _chat(conn, "new", natsume, "我回来了")
        system = await _system(temp_db_path, conn, "new")
        block = system[system.index("【上一次聊天的结尾】"):]
        assert f"玩家：{LAST_WORDS}\n夏目：加油，我等你" in block
        assert "天前）" in block.splitlines()[0]
        assert "更早的一次聊天" not in system
        assert "天前）" not in await _system(temp_db_path, conn, "new", offset=None)
        assert "【上一次聊天的结尾】" not in await _system(temp_db_path, conn, "new", cloud=False)


async def test_it_is_left_out_once_the_new_chat_is_under_way(temp_db_path):
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        await _chat(conn, "last", natsume, LAST_WORDS, "加油")
        await _chat(conn, "new", natsume, *[f"第{i}句" for i in range(8)])
        assert LAST_WORDS in await _system(temp_db_path, conn, "new")
        await _say(conn, "new", "user", "第8句")
        assert LAST_WORDS not in await _system(temp_db_path, conn, "new")


@pytest.mark.parametrize("other", ["character", "user", "channel", "later"])
async def test_only_an_earlier_chat_of_the_same_two_counts(temp_db_path, other):
    async with get_db(temp_db_path) as conn:
        natsume, nene = await _profile(conn, "夏目"), await _profile(conn, "宁宁")
        if other == "later":
            await _chat(conn, "new", natsume, "我回来了")
        await _chat(
            conn, "last", nene if other == "character" else natsume, LAST_WORDS, "加油",
            user="someone" if other == "user" else "", channel="qq" if other == "channel" else "web")
        if other != "later":
            await _chat(conn, "new", natsume, "我回来了")
        assert LAST_WORDS not in await _system(temp_db_path, conn, "new")


async def test_a_deleted_chat_is_not_remembered(temp_db_path):
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        await _chat(conn, "last", natsume, LAST_WORDS, "加油")
        await _chat(conn, "new", natsume, "我回来了")
        await conn.commit()
        await crud.delete_session(conn, "last")
        assert LAST_WORDS not in await _system(temp_db_path, conn, "new")


async def test_a_picture_shown_at_the_end_of_the_last_chat_is_known(temp_db_path):
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        await _chat(conn, "last", natsume, "好看吗", "很适合你")
        await conn.execute("UPDATE messages SET picture = 'a.png' WHERE role = 'user'")
        await _chat(conn, "new", natsume, "我回来了")
        assert "玩家：（这句话当时附了一张照片）好看吗\n夏目：很适合你" in await _system(temp_db_path, conn, "new")
