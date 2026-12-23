"""The character recalls what was said long ago when the player brings it up again."""

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.old_chat_lookup import find_exchanges, topic_words
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.pictures import PICTURE_ONLY

RAMEN = ("车站后面新开了一家拉面店，豚骨汤很浓", "那下次带我去呀")


def _filler(count: int) -> list[str]:
    return [("嗯，继续说吧" if i % 2 else f"随便聊聊第{i}句") for i in range(count)]


async def _profile(conn, name: str) -> int:
    cursor = await conn.execute(
        "INSERT INTO voice_profiles(name, system_prompt, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)"
        " VALUES(?, '你是{character_name}', '', '', '', '')", (name,))
    return cursor.lastrowid


async def _chat(conn, sid: str, profile: int, *said: str, user: str = "", channel: str = "web") -> None:
    await conn.execute("INSERT INTO sessions(id, voice_profile_id, user_id, channel) VALUES(?,?,?,?)", (sid, profile, user, channel))
    await conn.executemany(
        "INSERT INTO messages(session_id, role, content_chinese, created_at) VALUES(?,?,?,'2026-12-01 12:00:00')",
        [(sid, "assistant" if i % 2 else "user", text) for i, text in enumerate(said)])


async def _system(db_path, conn, prompt: str, *, sid: str = "now", cloud: bool = True) -> str:
    session = await crud.get_session(conn, sid)
    profile = await crud.get_voice_profile(conn, session.voice_profile_id)
    messages = await ChatService(db_path=db_path)._prepare_messages(
        conn, sid, prompt, profile.name, active_profile=profile, session=session, recall_earlier=cloud, utc_offset_minutes=480)
    return messages[0].content


async def test_something_from_an_older_chat_comes_back_with_its_answer(temp_db_path):
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        await _chat(conn, "old", natsume, *_filler(20), *RAMEN, *_filler(20))
        await _chat(conn, "now", natsume, *_filler(12))
        system = await _system(temp_db_path, conn, "上次说的拉面还没去吃呢")
        block = system[system.index("【以前聊过的相关内容】"):].split("\n\n")[0]
        assert f"天前）\n玩家：{RAMEN[0]}\n夏目：{RAMEN[1]}" in block
        assert "随便聊聊" not in block
        assert "【以前聊过的相关内容】" not in await _system(temp_db_path, conn, "你今天过得怎么样")
        assert "【以前聊过的相关内容】" not in await _system(temp_db_path, conn, "上次说的拉面还没去吃呢", cloud=False)


async def test_the_start_of_a_very_long_chat_is_found_but_not_what_the_model_already_sees(temp_db_path):
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        await _chat(conn, "now", natsume, *RAMEN, *_filler(130), "图书馆的猫生小猫了", "真可爱")
        assert RAMEN[0] in await _system(temp_db_path, conn, "还记得那家拉面店吗")
        assert "【以前聊过的相关内容】" not in await _system(temp_db_path, conn, "还记得图书馆的小猫吗")


async def test_what_does_not_fit_into_the_transcript_is_still_found(temp_db_path):
    """Long lines fill the shortened transcript early, so it can reach back less far than its row limit."""
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        long_lines = [f"第{i}句" + "今天真的很忙很累" * 11 for i in range(70)]
        await _chat(conn, "now", natsume, *RAMEN, *long_lines)
        system = await _system(temp_db_path, conn, "还记得那家拉面店吗")
        assert "第69句" not in system.split("【以前聊过的相关内容】")[0] and "第2句" not in system
        assert RAMEN[0] in system


@pytest.mark.parametrize("other", ["character", "user", "channel"])
async def test_only_chats_of_the_same_two_are_searched(temp_db_path, other):
    async with get_db(temp_db_path) as conn:
        natsume, nene = await _profile(conn, "夏目"), await _profile(conn, "宁宁")
        await _chat(
            conn, "old", nene if other == "character" else natsume, *RAMEN, *_filler(12),
            user="someone" if other == "user" else "", channel="qq" if other == "channel" else "web")
        await _chat(conn, "now", natsume, *_filler(12))
        assert RAMEN[0] not in await _system(temp_db_path, conn, "上次那家拉面店叫什么")


def _rows(*texts: str):
    return [("s", "assistant" if i % 2 else "user", text) for i, text in enumerate(texts)]


def test_one_shared_word_brings_back_more_only_when_the_player_points_back():
    rows = _rows("我买了新相机", "拍张照吧", "相机进水了", "快擦干", *_filler(40))
    assert find_exchanges("上次那个相机坏了", rows) == [[0, 1], [2, 3]]
    assert find_exchanges("帮我挑个相机", rows) == [[2, 3]]


def test_a_word_said_all_the_time_does_not_point_anywhere():
    rows = _rows(*["琉璃部长早" if i % 2 == 0 else "早" for i in range(60)])
    assert find_exchanges("琉璃以前是部长吗", rows) == []


def test_the_best_three_exchanges_are_kept_in_order():
    rows = _rows("拉面", "嗯", "拉面店", "嗯", "拉面店豚骨", "嗯", "那家拉面店豚骨", "嗯", "拉面店", "嗯", *_filler(40))
    assert find_exchanges("上次那家豚骨拉面店", rows) == [[4, 5], [6, 7], [8, 9]]


def test_small_talk_and_grammar_are_not_topics():
    assert topic_words("你今天过得怎么样，我有点累了，想早点休息") == set()
    assert topic_words("Steam 上的星空观测") == {"steam", "星空", "空观", "观测"}


async def test_each_picture_shown_without_a_word_is_its_own_match(temp_db_path):
    async with get_db(temp_db_path) as conn:
        natsume = await _profile(conn, "夏目")
        await _chat(
            conn, "old", natsume, *_filler(20), PICTURE_ONLY, "这只橘猫好胖呀", *_filler(4), PICTURE_ONLY, "又是橘猫，这次在屋顶", *_filler(4),
            "好看吗", "很适合你",
        )
        await conn.execute("UPDATE messages SET picture = 'a.png' WHERE content_chinese IN (?, '好看吗')", (PICTURE_ONLY,))
        await _chat(conn, "now", natsume, *_filler(12))
        cats = await _system(temp_db_path, conn, "还记得那只橘猫吗")
        assert f"玩家：{PICTURE_ONLY}\n夏目：这只橘猫好胖呀" in cats and f"玩家：{PICTURE_ONLY}\n夏目：又是橘猫" in cats
        # A line sent with a picture is found by asking for the picture.
        assert "玩家：（这句话当时附了一张照片）好看吗\n夏目：很适合你" in await _system(temp_db_path, conn, "上次那张照片呢")
