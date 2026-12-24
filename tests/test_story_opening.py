"""A chat can begin with a situation the player chose."""

import json

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.services.chat_backup import validate_adv_settings
from galgame2voice.services.chat_pipelines.reply_ideas import build_ideas_messages
from galgame2voice.services.chat_pipelines.silent_turn import build_silent_turn_hint
from galgame2voice.services.chat_pipelines.story_opening import build_story_opening_hint
from galgame2voice.services.chat_service import ChatService


async def test_the_character_begins_there_and_later_only_remembers_it(temp_db_path):
    service = ChatService(db_path=temp_db_path)
    async with get_db(temp_db_path) as conn:
        await conn.execute(
            "INSERT INTO sessions(id, settings_json) VALUES('s', ?)", (json.dumps({"advOpening": "突然下雨，\n我们在躲雨"}),))

        async def system(prompt: str) -> str:
            session = await crud.get_session(conn, "s")
            return (await service._prepare_messages(conn, "s", prompt, "夏目", session=session))[0].content

        first = await system("……")
        assert "「突然下雨， 我们在躲雨」" in first and "直接从其中的一刻演起" in first
        assert "开场情景里此刻会说的话" in first and "自然地打个招呼" not in first
        assert "直接从其中的一刻演起" in await system("你也没带伞？"), "the player may speak first"
        for role, text in (("user", "……"), ("assistant", "雨好大")):
            await conn.execute("INSERT INTO messages(session_id, role, content_chinese) VALUES('s', ?, ?)", (role, text))
        later = await system("是啊")
        assert "「突然下雨， 我们在躲雨」" in later and "不要倒回去重演" in later and "直接从其中的一刻演起" not in later


@pytest.mark.parametrize("settings", [None, "坏的", "[]", "{}", '{"advOpening": ""}', '{"advOpening": " \\n"}', '{"advOpening": 3}'])
def test_a_chat_without_one_is_told_nothing(settings):
    session = type("Session", (), {"settings_json": settings})()
    assert build_story_opening_hint(session, beginning=True, can_name_place=True) is None


def test_the_place_is_asked_for_only_when_the_picture_can_change():
    session = type("Session", (), {"settings_json": '{"advOpening": "在水族馆"}'})()
    hints = [build_story_opening_hint(session, beginning=True, can_name_place=can) for can in (True, False)]
    assert ["scene" in hint for hint in hints] == [True, False]


def test_one_from_the_pack_is_told_as_the_characters_own_scene():
    text = "下雨了。\n「你也没带伞？」" + "雨越下越大。" * 100
    session = type("Session", (), {"settings_json": json.dumps({"advOpening": text})})()
    pack = CharacterBehaviorConfig(openings=[{"title": "雨天", "text": f" {text} "}]).openings
    first, later = (build_story_opening_hint(session, beginning=b, can_name_place=False, written=pack) for b in (True, False))
    assert "作者替你写好的第一幕" in first and "「我」是玩家" not in first and "雨越下越大。" * 100 in first
    assert "不要倒回去重演" in later and len(later) < 700
    assert "「我」是玩家" in build_story_opening_hint(session, beginning=True, can_name_place=False)


def test_an_ordinary_silent_opening_still_says_hello():
    assert "自然地打个招呼" in build_silent_turn_hint("……", opening=True)


def test_backups_carry_it_and_reply_ideas_know_it():
    assert validate_adv_settings({"advOpening": "在躲雨"}) == {"advOpening": "在躲雨"}
    assert validate_adv_settings({"advOpening": "雨" * 1501}) == {} == validate_adv_settings({"advOpening": None})
    assert "在躲雨" in build_ideas_messages("夏目", "", [], opening="在躲雨")[1].content
    assert "开场情景" not in build_ideas_messages("夏目", "", [])[1].content
