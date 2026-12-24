"""「设定资料」: a character is told a piece of its world only while the chat is about it."""

from types import SimpleNamespace

from galgame2voice.database.session import get_db, init_db
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.schemas.character_behavior_rules import LoreEntry
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.chat_pipelines.lore import pick_lore
from galgame2voice.services.session_manager import SessionManager


def _entry(content, *keywords):
    return LoreEntry(keywords=list(keywords), content=content)


def test_only_what_was_just_mentioned():
    lore = [_entry("年糕是橘猫", "年糕", "猫"), _entry("花店在三楼", "花店"), _entry("Al 是她哥哥", "Al")]
    assert pick_lore(lore, ["你好"]) == []
    assert pick_lore(lore, ["你家猫呢"]) == ["年糕是橘猫"]
    # A follow-up that does not name the subject still finds it; an old subject is over.
    assert pick_lore(lore, ["去花店吗", "好啊", "几点关门"]) == ["花店在三楼"]
    assert pick_lore(lore, ["去花店吗", "好啊", "嗯", "晚安"]) == []
    assert pick_lore(lore, ["that is also fine"]) == []
    assert pick_lore(lore, ["问AL吧"]) == ["Al 是她哥哥"]


def test_the_newest_subject_wins_when_there_is_too_much():
    lore = [_entry("旧" * 1500, "花店"), _entry("新" * 1500, "猫"), _entry("短", "花店")]
    assert pick_lore(lore, ["花店", "猫"]) == ["新" * 1500, "短"]
    assert pick_lore([_entry("长" * 3000, "猫")], ["猫"]) == ["长" * 2000]
    assert len(pick_lore([_entry(f"第{i}条", "猫") for i in range(20)], ["猫"])) == 6


async def test_it_reaches_the_model_after_the_part_that_never_changes(tmp_path, monkeypatch):
    config = CharacterBehaviorConfig(lore=[_entry("年糕是橘猫，怕打雷", "年糕")])
    monkeypatch.setattr(context_builder, "resolve_character_behavior", lambda name: config)
    db_path = tmp_path / "lore.db"
    await init_db(db_path)
    prompts = []
    for said in ("你好", "年糕在干嘛"):
        async with get_db(db_path) as conn:
            context = await build_chat_context(
                conn=conn, session_id="s", user_prompt=said, session_manager=SessionManager(db_path), memory_service=None,
                active_profile=SimpleNamespace(id=1, name="小夜", system_prompt="你是小夜。"),
                session=SimpleNamespace(user_id="u", voice_profile_id=1, settings_json="{}"),
            )
        prompts.append(context[0])
    assert "怕打雷" not in prompts[0].content
    assert prompts[1].content.index("怕打雷") > prompts[1].stable_chars
    stable = prompts[0].stable_chars
    assert prompts[0].content[:stable] == prompts[1].content[:stable]
