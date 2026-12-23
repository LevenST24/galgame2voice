"""The character knows its own diary once the player brings it up."""

from datetime import date

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.diary_recall import pick_entries
from galgame2voice.services.chat_service import ChatService

ENTRIES = [("2026-12-23", "今天一起看了烟花。"), ("2026-12-22", "你说考试很累。"), ("2026-12-02", "那只橘猫真胖。")]
TODAY = date(2026, 12, 24)


@pytest.mark.parametrize(
    ("said", "days"),
    [
        ("我偷看了你的日记", [23]),
        ("你昨天的日记写得真好", [23]),
        ("前天的日记是真的吗", [22, 23]),
        ("12月2日的日记呢", [2, 23]),
        ("日记里那只橘猫后来呢", [2, 23]),
    ],
)
def test_the_newest_entry_and_the_one_meant_are_picked(said, days):
    assert [day.day for day, _ in pick_entries(ENTRIES, said, TODAY)] == days


def test_february_is_not_december():
    entries = [("2026-12-23", "a"), ("2026-02-02", "b")]
    assert [text for _, text in pick_entries(entries, "12月2日的日记", TODAY)] == ["a"]
    assert [text for _, text in pick_entries(entries, "2月2号的日记", TODAY)] == ["b", "a"]


def test_without_an_entry_there_is_nothing_to_know():
    assert pick_entries([], "日记", TODAY) == []


async def _system(db_path, conn, prompt: str, channel: str = "web", cloud: bool = True) -> str:
    await conn.execute("UPDATE sessions SET channel = ? WHERE id = 's'", (channel,))
    session = await crud.get_session(conn, "s")
    profile = await crud.get_voice_profile(conn, session.voice_profile_id)
    messages = await ChatService(db_path=db_path)._prepare_messages(
        conn, "s", prompt, profile.name, active_profile=profile, session=session, recall_earlier=cloud, utc_offset_minutes=480)
    return messages[0].content


async def test_the_diary_is_there_only_while_it_is_talked_about(temp_db_path):
    async with get_db(temp_db_path) as conn:
        ids = []
        for name in ("夏目", "栞"):
            cursor = await conn.execute(
                "INSERT INTO voice_profiles(name, system_prompt, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)"
                " VALUES(?, '你是{character_name}', '', '', '', '')", (name,))
            ids.append(cursor.lastrowid)
        for profile, text in zip(ids, ("其实很想你。\n【秘密】", "别人的心事。"), strict=True):
            await conn.execute(
                "INSERT INTO diary_entries(voice_profile_id, day, character_name, text, written_at) VALUES(?, '2026-12-22', '', ?, '')",
                (profile, text))
        await conn.execute("INSERT INTO sessions(id, voice_profile_id, user_id, channel) VALUES('s', ?, '', 'web')", (ids[0],))

        asked = await _system(temp_db_path, conn, "我看了你的日记")
        assert "【你写过的日记】" in asked and "12月22日：其实很想你。 「秘密」" in asked and "别人的心事" not in asked
        for other in (
            await _system(temp_db_path, conn, "今天吃什么"),
            await _system(temp_db_path, conn, "我看了你的日记", channel="qq"),
            await _system(temp_db_path, conn, "我看了你的日记", cloud=False),
        ):
            assert "【你写过的日记】" not in other

        for role, text in (("user", "我看了你的日记"), ("assistant", "啊……你看了？")):
            await conn.execute("INSERT INTO messages(session_id, role, content_chinese) VALUES('s', ?, ?)", (role, text))
        assert "【你写过的日记】" in await _system(temp_db_path, conn, "真的吗")
