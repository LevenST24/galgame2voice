"""How the character warms to the player, the story events that opens, and the pack file that says so."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_behavior import MAX_BEHAVIOR_BYTES, CharacterBehaviorConfig
from galgame2voice.services import character_behavior as behavior_files
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR, NATSUME_BUILTIN_BEHAVIOR, reset_character_behavior,
    resolve_character_behavior, save_character_behavior, select_triggered_story_event,
)
from galgame2voice.services.chat_pipelines.context_builder import clear_story_event_history
from tests.companion_support import (
    ScriptedModel, add_chat, add_voice, asked_model, browser, done, reply, service_with, system_prompt, write_pack,
)

RIN = {
    "positive_keywords": [{"id": "cake", "keywords": ["草莓蛋糕", "草莓塔"], "delta": 4, "reason": "sweet_tooth",
                           "cooldown_turns": 2, "daily_cap": 6}],
    "negative_keywords": [{"id": "rude", "keywords": ["烦死了", "闭嘴"], "delta": -3, "reason": "rude_words"}],
    "easter_eggs": [{"id": "egg", "title": "星尘曲奇的秘密", "triggers": ["星尘曲奇"], "bonus_delta": 3, "emotion": "shy",
                     "one_time_bonus": True, "reaction_hint": "害羞地承认曲奇是自己偷偷烤的", "unlock_note": "已解锁烘焙小秘密"}],
    "relationship_stages": [{"min_score": 12, "title": "放学同行", "prompt_guidance": "像熟悉的同桌一样聊天"},
                            {"min_score": 0, "title": "陌生同学", "prompt_guidance": "保持礼貌距离"}],
    "milestones": [{"id": "tea", "level": 1, "min_score": 10, "title": "天台红茶", "prompt_unlock": "可以邀请玩家去天台"},
                   {"id": "walk", "level": 2, "title": "放学同行"}],
    "story_events": [
        {"id": "stars", "title": "星空约定", "min_level": 2, "keywords": ["曲奇"], "prompt_hint": "约定去天台\n看星星。",
         "choices": ["答应她", "再想想"]},
        {"id": "sea", "title": "潮声", "min_level": 2, "keywords": ["曲奇"], "scene": "seaside_sunset", "prompt_hint": "哼起旧歌。",
         "once": False},
    ],
}


@pytest.fixture
async def world(tmp_path, monkeypatch, isolate_test_database):
    """Packs of 星野铃 (own behaviour), 四季夏目, 爱丽丝 (none) and a broken one; two voices made without a pack."""
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    clear_story_event_history()
    root = tmp_path / "characters"
    rin = write_pack(root / "rin", "星野铃", RIN, aliases=["小铃"])
    write_pack(root / "natsume", "四季夏目")
    alice = write_pack(root / "alice", "爱丽丝")
    write_pack(root / "broken", "坏包角色", "{not valid json")
    db = isolate_test_database
    async with get_db(db) as conn:
        for name in ("星野铃", "四季夏目", "爱丽丝", "坏包角色", "自定义纯音色", "小铃"):
            await add_voice(conn, name, ref_audio=str(rin / "refs/gentle.wav"))
    affection = AffectionService(db)

    async def turn(text, user="u", who=1, name="星野铃", day="2026-12-13", **more):
        return await affection.handle_turn_affection(
            user_id=user, character_id=who, user_text=text, character_name=name, today_date_str=day, **more)

    async def state(user="u", who=1, **changes):
        async with get_db(db) as conn:
            if changes:
                await crud.update_character_affection(conn, user, who, CharacterAffectionUpdate(**changes))
            return await crud.get_or_create_character_affection(conn, user_id=user, character_id=who)

    async with browser() as http:
        yield SimpleNamespace(db=db, rin=rin, alice=alice, http=http, turn=turn, state=state, affection=affection)


PLAIN, COMPLIMENT, LORE = ["base_turn"], ["base_turn", "compliment"], ["base_turn", "character_preference"]


@pytest.mark.parametrize(("points", "reasons", "texts"), [
    (1, PLAIN, ["今天天气不错", "", "我一点都不喜欢你，真讨厌", "你真不可爱", "别夸你了", "我不太喜欢女仆装", "我才不觉得你可爱",
                "我不会再喜欢你了", "你不再可爱了", "你不够温柔", "你可爱个鬼", "你哪里可爱了", "可爱什么啊", "你以为你很可爱吗"]),
    (3, COMPLIMENT, ["夏目你好可爱好漂亮呀", "你也不是不可爱啦", "不得不喜欢你", "我从来没这么喜欢你", "我特别喜欢你", "谢谢你什么都帮我",
                     "我还以为你会生气，你真温柔", "虽然今天心情不好，但夏目真可爱", "我其实更喜欢夏目"]),
    (4, LORE, ["我们一起喝杯咖啡加糖吧", "我特别喜欢女仆装", "星光咖啡馆什么时候开门？"]),
    (6, [*COMPLIMENT, "character_preference"], ["夏目真可爱，我们一起喝咖啡加糖吧"]),
])
def test_kind_words_earn_affection_and_denied_ones_do_not(points, reasons, texts):
    for text in texts:
        earned, why = AffectionService(":memory:").calculate_turn_points(text, character_name="四季夏目")
        assert (earned, [reason for reason in why if "(" not in reason]) == (points, reasons), text


async def test_only_natsume_reacts_to_her_own_lore(world):
    for name, egg, points in (("四季夏目", "easter_egg_zaozi", 3), ("千早爱音", None, 3)):
        told = await world.turn("枣子姐最可爱了！", user=name, who=2, name=name)
        assert ((told["easter_egg"] or {}).get("id"), told["points_earned"]) == (egg, points)
        assert (told["emotion"] == "tsundere") is bool(egg)
    assert world.affection.calculate_turn_points("我们一起喝杯咖啡加糖吧", character_name="千早爱音")[0] == 1


async def test_a_day_earns_only_so_much_and_the_level_follows_the_score(world):
    for day, gains in (("2026-12-13", (6, 6, 3, 0)), ("2026-12-14", (6,))):
        for gained in gains:
            told = await world.turn("夏目真可爱，我们一起喝咖啡加糖吧！", user="fan", who=2, name="四季夏目", day=day)
            assert told["points_earned"] == gained
    assert (told["score"], told["level"], told["level_up"], told["daily_points_earned"]) == (21, 2, True, 6)
    for score, level, up in (
        (18, 1, False), (19, 2, True), (39, 3, True), (59, 4, True), (79, 5, True), (100, 5, False)):
        await world.state(affection_score=score, affection_level=1)  # a level written by hand does not count
        told = await world.turn("你好")
        assert (told["score"], told["level"], told["level_up"]) == (min(score + 1, 100), level, up)


async def test_a_packs_own_rules_over_several_turns(world):
    for text, points, score, stage, reasons, news in (
        ("带了草莓蛋糕和星尘曲奇给你！", 8, 8, "陌生同学", ["sweet_tooth", "easter_egg_bonus"], []),
        ("再来一块草莓蛋糕和星尘曲奇", 1, 9, "陌生同学", [], []),  # still tired of cake, and the secret is out
        ("草莓蛋糕真香", 1, 10, "陌生同学", [], ["tea"]),
        ("草莓蛋糕！", 3, 13, "放学同行", ["sweet_tooth"], []),  # only 2 of the 6 points a day are left
        ("烦死了，闭嘴", -2, 11, "陌生同学", ["rude_words"], []),
        ("其实一点也不烦死了", 1, 12, "放学同行", [], []),
    ):
        told = await world.turn(text, daily_limit=30)
        assert (told["points_earned"], told["score"], told["level_name"]) == (points, score, stage), text
        assert [r for r in told["reasons"] if " (" not in r and r != "base_turn"] == reasons, text
        assert [m["id"] for m in told["new_milestones"]] == news, text
    assert told["emotion"] == "shy" and told["daily_points_earned"] == 14 and told["unlocked_count"] == 2
    assert set((await world.state()).unlocked_dialogues) == {"egg", "tea"}
    async with get_db(world.db) as conn:
        await add_chat(conn, "s", 1, user="u")
        prompt = await system_prompt(world.db, conn, "s", "你还记得星尘曲奇吗？")
    for words in ("放学同行", "像熟悉的同桌一样聊天", "可以邀请玩家去天台", "害羞地承认曲奇是自己偷偷烤的", "已解锁烘焙小秘密"):
        assert words in prompt
    assert "保持礼貌距离" not in prompt


async def test_turns_at_the_same_time_lose_nothing(world):
    await asyncio.gather(*(world.turn(text) for text in ("星尘曲奇", "你好", "早")))
    row = await world.state()
    assert (row.interaction_count, row.affection_score, row.unlocked_dialogues) == (3, 6, ["egg"])
    await world.state(affection_score=1)
    assert (await world.turn("闭嘴"))["score"] == 0, "it never falls below zero"


async def test_a_restored_backup_does_not_freeze_a_topic_and_the_mood_named_by_the_model_is_kept(world):
    for turns_so_far in (20, 2):
        await world.state(interaction_count=turns_so_far)
        assert "sweet_tooth" in (await world.turn("草莓蛋糕"))["reasons"]
    for named, mood in (("  Happy  ", "happy"), ("傲娇 ", "tsundere"), ("", "tsundere"), ("unknown", "tsundere")):
        assert (await world.turn("你好", explicit_emotion=named))["emotion"] == mood


async def test_a_reply_reports_the_level_the_secret_and_the_story_event_once(world):
    model = ScriptedModel()
    service = service_with(model, world.db)
    async with get_db(world.db) as conn:
        await add_chat(conn, "s", 1, user="u", settings='{"advBackground": "none"}')
    await world.state(affection_score=18)

    async def says(prompt, **more):
        model.reply = reply("嗯。", **more)
        return done([event async for event in service.stream_chat(prompt=prompt, session_id="s")])

    first = await says("给你带了星尘曲奇", choices=["模型的选项A", "模型的选项B"])
    assert first["affection"]["level_up"] and first["affection"]["easter_egg"]["id"] == "egg"
    assert [m["title"] for m in first["affection"]["new_milestones"]] == ["天台红茶", "放学同行"]
    # The event is chosen by the level before this turn, so it comes with the next one.
    assert "story_event" not in first and first["choices"] == ["模型的选项A", "模型的选项B"]
    second = await says("曲奇好吃吗", choices=["模型的选项A", "模型的选项B"])
    assert second["story_event"] == {"id": "stars", "title": "星空约定"} and second["choices"] == ["答应她", "再想想"]
    assert "（星空约定）约定去天台 看星星。" in model.asked[0].content
    assert second["affection"]["new_milestones"] == [] and not second["affection"]["level_up"]
    await service.aclose()  # a restart waits for the event to be noted as seen
    clear_story_event_history()
    third = await says("还有曲奇哦")
    assert "story_event" not in third and "choices" not in third and "【触发剧情事件】" not in model.asked[0].content
    await service.aclose()

    async with get_db(world.db) as conn:
        for sid, user, place, title in (
            ("sea", "u", "", "潮声"), ("sky", "u", "none", None), ("new", "friend", "none", "星空约定")):
            await add_chat(conn, sid, 1, user=user, settings=json.dumps({"advBackground": place}))
            await crud.update_character_affection(conn, user, 1, CharacterAffectionUpdate(affection_score=25))
            lines = [line for line in (await system_prompt(world.db, conn, sid, "曲奇")).splitlines() if "【触发剧情" in line]
            assert len(lines) == bool(title) and (not title or title in lines[0])


async def test_a_voice_that_only_shares_an_alias_gets_nothing_of_the_pack(world):
    (world.rin / "portrait/casual").mkdir(parents=True)
    (world.rin / "portrait/casual/01.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(8) + (10).to_bytes(4, "big") * 2)
    async with get_db(world.db) as conn:
        await add_chat(conn, "own", 1, user="u")
        await add_chat(conn, "alike", 6, user="u")
        for face in ("微笑", "浅笑"):  # an edited portrait counts at once
            (world.rin / "portrait/expressions.json").write_text(json.dumps({
                "costumes": {"casual": {"sprites": {"01": {"file": "01.png"}}}}, "faces": {"01": {"label": face}},
                "expression_sets": {"gentle": [{"id": "01"}]}}), encoding="utf-8")
            assert (await asked_model(world.db, conn, "own", "你好")).menu["faces"] == [face]
        alike = await asked_model(world.db, conn, "alike", "星尘曲奇")
    # Only the place that comes with the app, none of the pack's faces.
    assert alike.menu["scenes"] == ["builtin_shiori/seaside_sunset"] and not alike.menu["faces"]
    assert "阶段一" in alike[0].content
    assert not any(words in alike[0].content for words in ("保持礼貌距离", "天台", "曲奇是自己"))


RAIN = {"id": "rain", "title": "雨夜", "max_level": 3, "scene": "cafe/rain", "prompt_hint": "躲雨", "choices": ["撑伞", "同行"]}
STARS = {"id": "stars", "title": "观星", "min_level": 2, "max_level": 4, "keywords": ["星星", "Star"], "prompt_hint": "星座",
         "once": False}
CHAT = {"id": "chat", "title": "闲聊", "prompt_hint": "聊聊", "once": False}
BEACH = {"id": "beach", "title": "海边", "scene": "beach", "prompt_hint": "海", "once": False}


@pytest.mark.parametrize(("events", "level", "message", "scene", "seen", "reasons"), [
    ([RAIN, STARS, CHAT], 2, "星星", "cafe/rain", [], ["triggered", "not_reached", "not_reached"]),
    ([RAIN, STARS, CHAT], 2, "星星", "rain", [], ["scene_mismatch", "triggered", "not_reached"]),
    ([RAIN, STARS, CHAT], 3, "a STAR", "cafe/rain", ["rain", "stars"], ["once_seen", "triggered", "not_reached"]),
    ([RAIN, STARS, CHAT], 1, "星星", None, [], ["scene_mismatch", "level_low", "triggered"]),
    ([RAIN, STARS, CHAT], 4, "你好", "cafe/rain", [], ["level_high", "keyword_missing", "triggered"]),
    ([RAIN], 3, "", "cafe/rain", [], ["triggered"]), ([STARS], 4, "star", None, [], ["triggered"]),
    ([BEACH], 1, "", "summer/beach", [], ["triggered"]), ([BEACH], 1, "", "cafe/rain", [], ["scene_mismatch"]),
])
async def test_the_preview_explains_what_the_chat_would_choose(world, events, level, message, scene, seen, reasons):
    draft = {"story_events": events}
    told = (await world.http.post("/api/characters/1/behavior/story-preview", json={
        "config": draft, "level": level, "message": message, "scene": scene, "seen_event_ids": seen})).json()
    checks = [(check["reason"], check["triggered"]) for check in told["checks"]]
    assert checks == [(reason, reason == "triggered") for reason in reasons]
    config = CharacterBehaviorConfig.model_validate(draft)
    hit = select_triggered_story_event(config, level=level, user_message=message, scene_id=scene, seen_event_ids=seen)
    expected = events[reasons.index("triggered")] if "triggered" in reasons else None
    assert (hit and hit.id) == (told["triggered"] and told["triggered"]["id"]) == (expected and expected["id"])
    assert expected is None or told["triggered"]["choices"] == expected.get("choices", [])


async def _behavior(world, method, who, **body):
    return await world.http.request(method, f"/api/characters/{who}/behavior", **body)


async def test_the_behaviour_of_each_kind_of_character_is_shown(world):
    rin = CharacterBehaviorConfig.model_validate(RIN)
    for who, source, config, writable in (
        (1, "pack", rin, True), (2, "builtin_natsume", NATSUME_BUILTIN_BEHAVIOR, True),
        (3, "default", GENERIC_DEFAULT_BEHAVIOR, True), (4, "default", GENERIC_DEFAULT_BEHAVIOR, True),
        (5, "default", GENERIC_DEFAULT_BEHAVIOR, False), (6, "default", GENERIC_DEFAULT_BEHAVIOR, False),
    ):
        shown = (await _behavior(world, "GET", who)).json()
        assert (shown["source"], shown["writable"], shown["has_pack_folder"]) == (source, writable, writable)
        assert shown["config"] == config.model_dump(mode="json")
        assert ("JSON" in (shown["validation_warning"] or "")) is (who == 4)


async def test_saved_behaviour_counts_at_once_and_can_be_reset(world):
    draft = {"positive_keywords": [{"keyword": "潮汐诗集", "delta": 7}], "inherit_default_compliments": False}
    for who, name, fallback in ((1, "星野铃", "default"), (2, "四季夏目", "builtin_natsume"), (4, "坏包角色", "default")):
        resolve_character_behavior(name)
        saved = await _behavior(world, "PUT", who, json=draft)
        assert (saved.status_code, saved.json()["source"], saved.json()["validation_warning"]) == (200, "pack", None)
        assert world.affection.calculate_turn_points("你真可爱，潮汐诗集", character_name=name)[0] == 8
        for removed in (True, False):
            reset = (await _behavior(world, "DELETE", who)).json()
            assert (reset["removed"], reset["source"]) == (removed, fallback)
        assert resolve_character_behavior(name) in (GENERIC_DEFAULT_BEHAVIOR, NATSUME_BUILTIN_BEHAVIOR)
    # A voice without a pack has nowhere to save, and never writes into the pack whose alias it shares.
    for who in (5, 6):
        for method, body in (("PUT", {"json": draft}), ("DELETE", {})):
            refused = await _behavior(world, method, who, **body)
            assert refused.status_code == 400 and "未关联本地角色包" in refused.json()["detail"]


async def test_a_behaviour_file_that_cannot_be_used_is_refused_and_explained(world, tmp_path):
    bad = await _behavior(world, "PUT", 3, json={"positive_keywords": [{"keywords": ["糖"], "delta": -1}]})
    assert bad.status_code == 422 and not (world.alice / "behavior.json").exists()
    for content, warning in (
        ("[]", "JSON 对象"), (json.dumps({"milestones": [{"id": "a", "level": 9}]}), "milestones.0.level"),
        ("{" + " " * MAX_BEHAVIOR_BYTES + "}", "512 KiB")):
        (world.alice / "behavior.json").write_text(content, encoding="utf-8")
        shown = (await _behavior(world, "GET", 3)).json()
        assert shown["source"] == "default" and warning in shown["validation_warning"]
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (world.alice / "behavior.json").unlink()
    try:
        (world.alice / "behavior.json").symlink_to(outside)
    except OSError:
        pytest.skip("this system makes no symbolic links")
    assert "符号链接" in (await _behavior(world, "GET", 3)).json()["validation_warning"]
    for method, body in (("PUT", {"json": RIN}), ("DELETE", {})):
        refused = await _behavior(world, method, 3, **body)
        assert refused.status_code == 422 and "符号链接" in refused.json()["detail"]
    assert outside.read_text(encoding="utf-8") == "{}"


def test_a_failed_save_leaves_the_folder_as_it_was(tmp_path, monkeypatch):
    config, pack = CharacterBehaviorConfig.model_validate(RIN), tmp_path / "pack"
    pack.mkdir()
    (pack / "Behavior.json").write_text(json.dumps({"base_turn_points": 5}), encoding="utf-8")
    with monkeypatch.context() as patch:
        def full(*_):
            raise OSError("disk full")

        patch.setattr(behavior_files.os, "replace", full)
        with pytest.raises(OSError, match="disk full"):
            save_character_behavior(pack, config)
    assert [path.name for path in pack.iterdir()] == ["Behavior.json"]
    assert resolve_character_behavior("爱丽丝", pack_dir=pack).base_turn_points == 5
    save_character_behavior(pack, config)
    assert [path.name for path in pack.iterdir()] == ["behavior.json"], "the other spelling is replaced"
    assert resolve_character_behavior("爱丽丝", pack_dir=pack) == config
    assert reset_character_behavior(pack) and not list(pack.iterdir()) and not reset_character_behavior(pack)


EVENT = {"id": "e", "title": "A", "prompt_hint": "h"}
EGG = {"id": "e", "triggers": ["a"]}
STAGE = {"min_score": 0, "title": "A", "prompt_guidance": "x"}


@pytest.mark.parametrize("draft", [
    *({"positive_keywords": [rule]} for rule in (
        {"keywords": ["a"], "delta": 99}, {"keywords": ["a"], "delta": 0}, {"keywords": []}, {"keywords": ["  "]})),
    {"negative_keywords": [{"keywords": ["a"], "delta": 2}]}, {"min_turn_points": 5}, {"milestones": [{"id": "m"}] * 2},
    {"easter_eggs": [EGG, EGG]}, {"easter_eggs": [{**EGG, "emotion": "nonexistent"}]}, {"story_events": [EVENT, EVENT]},
    *({"relationship_stages": stages} for stages in ([STAGE, STAGE], [{**STAGE, "min_score": 10}])),
    *({"story_events": [{**EVENT, **bad}]} for bad in ({"title": " "}, {"min_level": 4, "max_level": 2})),
])
def test_a_draft_that_makes_no_sense_is_refused(draft):
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate(draft)


def test_what_an_author_writes_is_tidied():
    config = CharacterBehaviorConfig.model_validate({
        "positive_keywords": [{"keywords": ["Tea", "tea", " Matcha "], "reason": " likes_tea "}],
        "relationship_stages": [{**STAGE, "min_score": 60, "level_name": "亲密"}, {**STAGE, "level_name": " "}],
        "story_events": [{**EVENT, "keyword": "roof", "scene": " ", "choices": [" A ", "", "A", "B", "C", "D", "E"]}],
        "easter_eggs": [{**EGG, "id": " star ", "emotion": " HAPPY ", "min_level": 2, "min_score": 30}],
    })
    [tea], [event], [egg] = config.positive_keywords, config.story_events, config.easter_eggs
    assert (tea.keywords, tea.reason, egg.id, egg.emotion) == (["Tea", "Matcha"], "likes_tea", "star", "happy")
    assert (event.keywords, event.scene, event.choices) == (["roof"], None, ["A", "B", "C", "D"])
    assert [config.resolve_stage(score).display_name for score in (-5, 59, 60, 200)] == ["A", "A", "亲密", "亲密"]
    assert [egg.is_eligible(*state) for state in ((1, 50), (2, 29), (2, 30), (2, None))] == [False, False, True, True]
