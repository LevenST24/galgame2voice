"""Long-term memory keeps the right facts: names, opposite preferences, old anchors and stages."""

from contextlib import closing
from datetime import datetime, timezone
import sqlite3

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, UserMemoryCreate, UserMemoryResponse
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


def _learned_name(service, text):
    facts = service.extract_facts_heuristic(text)
    return next((f["fact_value"] for f in facts if f["fact_key"] == "player_name"), None)


@pytest.mark.parametrize("text", [
    "我叫了个外卖", "我叫你别闹了。", "别叫我笨蛋！", "明天早上叫我起床", "你叫我干嘛？",
    "谁叫我是你哥呢", "你不可以叫我笨蛋", "以后别再叫我小鬼了", "再叫我一声哥哥", "叫我去买东西",
    "有事你叫我就行", "有事你叫我就行😊", "有事你叫我😊", "有事你叫我😊就好", "到了叫我就好。", "你叫我好了", "你叫我什么", "叫我怎么了",
    "我叫外卖了", "我叫个车", "我叫车了", "我叫醒你了", "叫我早点睡", "叫我明天去学校", "叫我晚上去接你",
    "叫我名字就好", "叫我全名", "叫我小名就行", "叫我小名可以吗", "我叫外卖去了", "你叫我有事吗？", "叫我有什么事",
    "你喊我名字叫我干嘛", "她喊我的名字叫我过去",
    "你把我名字叫错了", "你把我的名字叫成小红了", "我的名字叫错了", "我的名字叫得很好听",
    "老板叫我加班", "今天好累，老板叫我加班到十点", "老师叫我写作业", "领导叫我开会", "妈妈叫我洗碗",
    "同事叫我等他", "老板叫我陪客户", "老师叫我交作业", "他叫我带伞", "老师叫我背课文",
])
def test_everyday_phrases_are_not_taken_as_a_name(memory_service, text):
    assert _learned_name(memory_service, text) is None


@pytest.mark.parametrize("text,name", [
    ("我叫昂晴", "昂晴"), ("初次见面，我叫昂晴。", "昂晴"), ("以后你可以叫我昂晴店长。", "昂晴店长"),
    ("叫我翔太吧", "翔太"), ("以后叫我主人", "主人"), ("我叫做小明", "小明"),
    ("我叫早苗", "早苗"), ("我叫明日香", "明日香"), ("我叫车晓", "车晓"),
    ("别叫我笨蛋，我叫昂晴。", "昂晴"), ("我叫小明，有事你叫我就行", "小明"), ("我叫有希", "有希"),
    ("朋友都叫我小明", "小明"), ("老板叫我小王", "小王"), ("叫我学姐", "学姐"),
])
def test_names_are_still_learned(memory_service, text, name):
    assert _learned_name(memory_service, text) == name


@pytest.mark.parametrize("text,name", [
    ("叫我小明就行", "小明"), ("你可以叫我小明哦", "小明"), ("叫我阿明好了", "阿明"),
    ("叫我小明就好啦", "小明"), ("我叫小明呢", "小明"), ("叫我小明即可。", "小明"),
    ("叫我小明就可以了", "小明"), ("我叫小明嘛~", "小明"),
    ("叫我小明就行了", "小明"), ("叫我小明就好了", "小明"), ("你可以叫我小明了。", "小明"),
])
def test_words_after_a_name_are_not_part_of_it(memory_service, text, name):
    assert _learned_name(memory_service, text) == name


@pytest.mark.parametrize("text,name", [
    ("我叫小明，你叫我出来就行", "小明"), ("我叫昂晴，有事你叫我哈", "昂晴"), ("你可以叫我小明了吗？", "小明"),
    ("我叫小明，你把我名字叫错了", "小明"),
])
def test_a_nearby_call_me_phrase_keeps_the_name(memory_service, text, name):
    assert _learned_name(memory_service, text) == name


@pytest.mark.parametrize("text,key,value", [
    ("我最喜欢的是猫", "like_猫", "猫"),
    ("我喜欢的动漫是孤独摇滚", "like_孤独摇滚", "孤独摇滚"),
    ("我最讨厌的是香菜。", "dislike_香菜", "香菜"),
    ("我喜欢猫", "like_猫", "猫"),
])
def test_a_preference_said_as_x_is_y_keeps_only_y(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


@pytest.mark.parametrize("text", [
    "我最喜欢的不是猫",
    "我喜欢的才不是甜食",
    "我讨厌的不是你",
    "我不喜欢的不是香菜",
    "我讨厌的不会是你",
    "我喜欢的不一定是猫",
])
def test_a_negated_x_is_not_y_preference_is_not_saved(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


async def test_an_everyday_phrase_keeps_the_learned_nickname(memory_service, isolate_test_database):
    await memory_service.process_user_message("u1", 1, "我叫昂晴。")
    await memory_service.process_user_message("u1", 1, "我叫了个外卖，明天早上叫我起床")

    async with get_db(isolate_test_database) as conn:
        memories = await crud.list_memories(conn, user_id="u1", character_id=1)
        affection = await crud.get_character_affection(conn, user_id="u1", character_id=1)
    assert [m.fact_value for m in memories if m.fact_key == "player_name"] == ["昂晴"]
    assert affection.custom_nickname == "昂晴"


async def test_a_new_preference_replaces_the_opposite_one(memory_service, isolate_test_database):
    async def keys():
        async with get_db(isolate_test_database) as conn:
            return {m.fact_key for m in await crud.list_memories(conn, user_id="u1", character_id=1)}

    await memory_service.process_user_message("u1", 1, "我喜欢猫")
    await memory_service.process_user_message("u1", 1, "我讨厌猫")
    assert await keys() == {"dislike_猫"}

    await memory_service.process_user_message("u1", 1, "我最喜欢猫")
    assert await keys() == {"like_猫"}


async def test_the_name_is_recalled_behind_many_newer_memories(memory_service, isolate_test_database):
    async with get_db(isolate_test_database) as conn:
        await crud.upsert_memory(conn, UserMemoryCreate(
            user_id="u1", character_id=1, category="nickname", fact_key="player_name", fact_value="昂晴",
        ))
        await conn.execute("UPDATE user_memories SET updated_at = '2020-01-01 00:00:00';")
        await conn.executemany(
            "INSERT INTO user_memories (user_id, character_id, category, fact_key, fact_value, confidence) "
            "VALUES ('u1', 1, 'preference', ?, ?, 0.9);",
            [(f"like_{i}", f"爱好{i}") for i in range(210)],
        )
        await conn.commit()

    recalled = await memory_service.retrieve_relevant_memories("u1", 1, "今天做什么好呢", top_k=5)

    assert recalled[0].fact_key == "player_name"
    assert len(recalled) == 5


def test_a_memory_written_just_now_counts_as_recent(memory_service):
    now = datetime.now(timezone.utc)
    memory = UserMemoryResponse(
        id=1, user_id="u1", character_id=1, category="preference", fact_key="like_x", fact_value="x",
        confidence=1.0, updated_at=now.strftime("%Y-%m-%d %H:%M:%S"),
    )

    ((score, _),) = memory_service._score_candidate_memories([memory], "", now.timestamp())

    # Empty prompt, so no overlap: 0.3 * recency + 0.2 * confidence, with SQLite's UTC
    # timestamp read as UTC whatever the local time zone is.
    assert score == pytest.approx(0.5, abs=0.01)


def test_a_dislike_key_still_matches_its_topic(memory_service):
    # Only the key names the topic; the value shares one of its four characters.
    assert memory_service._calculate_overlap_score("你喜欢猫吗", "猫咪掉毛", "dislike_猫") == pytest.approx(0.8)


@pytest.mark.parametrize("score,stage", [
    (0, "阶段一"), (19, "阶段一"), (20, "阶段二"), (49, "阶段二"),
    (50, "阶段三"), (79, "阶段三"), (80, "阶段四"), (100, "阶段四"),
])
def test_the_stage_switches_with_the_level(memory_service, score, stage):
    block = memory_service.format_memory_prompt_block(
        None, {"score": score, "level": 1, "level_name": "x", "emotion": "normal"}
    )
    assert f"阶段行为准则：{stage}" in block


def test_a_level_without_a_score_maps_to_the_matching_stage(memory_service):
    block = memory_service.format_memory_prompt_block(
        None, {"level": 5, "level_name": "恋慕/誓约", "emotion": "normal"}
    )
    assert "阶段行为准则：阶段四" in block


async def test_level_up_follows_the_score_not_a_manually_written_level(memory_service, isolate_test_database):
    async with get_db(isolate_test_database) as conn:
        await crud.update_character_affection(conn, "u1", 1, CharacterAffectionUpdate(affection_score=50))
        await crud.update_character_affection(conn, "u1", 1, CharacterAffectionUpdate(affection_level=1))
        _, _, level_up = await crud.increment_affection(conn, "u1", 1, 1)
        assert level_up is False  # 50 -> 51 stays at Lv.3

        await crud.update_character_affection(conn, "u1", 1, CharacterAffectionUpdate(affection_score=75))
        await crud.update_character_affection(conn, "u1", 1, CharacterAffectionUpdate(affection_level=5))
        updated, gained, level_up = await crud.increment_affection(conn, "u1", 1, 5)
        assert gained == 5 and updated.affection_score == 80
        assert level_up is True  # 75 -> 80 reaches Lv.5


@pytest.mark.parametrize("text", [
    "你还记得我喜欢什么吗？", "你知道我讨厌什么吗", "猜猜我最喜欢什么", "我喜欢猫吗？", "我讨厌谁你知道吗",
    "我喜欢的人是谁",
])
def test_a_question_about_preferences_is_not_saved_as_one(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text,key,value", [
    ("我最喜欢狗了", "like_狗", "狗"), ("我喜欢猫啊！", "like_猫", "猫"), ("我讨厌香菜呀", "dislike_香菜", "香菜"),
    ("我喜欢的是狗", "like_狗", "狗"), ("我最喜欢哪吒", "like_哪吒", "哪吒"),
    ("我讨厌去酒吧", "dislike_去酒吧", "去酒吧"),
])
def test_a_trailing_particle_is_not_part_of_the_preference(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


def test_wording_around_a_like_does_not_change_the_thing(memory_service):
    def pairs(text):
        return [(f["fact_key"], f["fact_value"]) for f in memory_service.extract_facts_heuristic(text)]

    assert pairs("我喜欢猫吧") == [("like_猫", "猫")]
    assert pairs("我喜欢喝酒吧") == [("like_喝酒", "喝酒")]
    assert pairs("我喜欢网吧") == [("like_网吧", "网吧")]
    assert pairs("我可能喜欢猫") == []
    assert pairs("我现在不喜欢猫了") == [("dislike_猫", "猫")]
    assert pairs("我喜欢上了布丁") == [("like_布丁", "布丁")]
    assert pairs("我喜欢上了 Python") == [("like_Python", "Python")]
    assert pairs("这首歌太好听了，我喜欢上了！") == []
    assert pairs("我喜欢上了……") == []
    assert pairs("我喜欢上你了") == []
    assert pairs("我喜欢上你了……") == []
    assert pairs("我平时喜欢上她的歌") == [("like_她的歌", "她的歌")]
    assert pairs("我讨厌上你的当") == [("dislike_上你的当", "上你的当")]
    assert pairs("我讨厌上了年纪") == [("dislike_上了年纪", "上了年纪")]
    assert pairs("我喜欢过你") == []
    assert pairs("我讨厌过她的歌") == [("dislike_她的歌", "她的歌")]
    assert pairs("我喜欢过年") == [("like_过年", "过年")]
    assert pairs("我喜欢过山车") == [("like_过山车", "过山车")]
    assert pairs("我喜欢上海") == [("like_上海", "上海")]
    assert pairs("我喜欢上网") == [("like_上网", "上网")]
    assert pairs("我讨厌死你了") == []
    assert pairs("我讨厌死你了～") == []
    assert pairs("我讨厌死了你") == []
    assert pairs("我讨厌死了下雨天") == [("dislike_下雨天", "下雨天")]
    assert pairs("我讨厌死了 下雨天") == [("dislike_下雨天", "下雨天")]
    assert pairs("我喜欢死你了") == []
    assert pairs("我讨厌死了") == []
    assert pairs("我讨厌死了……") == []
    assert pairs("我讨厌死亡") == [("dislike_死亡", "死亡")]
    assert pairs("我喜欢去学校旁边那家面馆吃面，我喜欢去学校旁边那家面馆吃粉") == [
        ("like_去学校旁边那家面馆吃面", "去学校旁边那家面馆吃面"),
        ("like_去学校旁边那家面馆吃粉", "去学校旁边那家面馆吃粉"),
    ]


@pytest.mark.parametrize("text", [
    "我讨厌你啦", "我讨厌你啦……", "我讨厌你！", "我讨厌你……", "我讨厌你～",
    "我喜欢你", "我最喜欢您了", "其实我喜欢你很久了", "其实我喜欢你很久了……", "其实我喜欢你很久了吧", "我喜欢你很久啦", "我喜欢你好久了",
])
def test_feelings_about_the_character_are_not_saved_as_a_preference(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


def test_a_like_about_something_of_the_character_is_still_saved(memory_service):
    facts = memory_service.extract_facts_heuristic("我喜欢你的笑容")
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("like_你的笑容", "你的笑容")]


@pytest.mark.parametrize("text,expected", [
    ("我喜欢猫很多年了", [("like_猫", "猫")]),
    ("我喜欢猫很多年了……", [("like_猫", "猫")]),
    ("我喜欢猫很多年啦", [("like_猫", "猫")]),
    ("我喜欢猫很多年了吧", [("like_猫", "猫")]),
    ("我讨厌香菜好多年了", [("dislike_香菜", "香菜")]),
    ("我喜欢这首歌很久了", [("like_这首歌", "这首歌")]),
])
def test_how_long_a_like_has_lasted_is_not_part_of_it(memory_service, text, expected):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == expected


async def test_a_dislike_replaces_a_like_said_with_a_particle(memory_service, isolate_test_database):
    await memory_service.process_user_message("u1", 1, "我最喜欢狗了")
    await memory_service.process_user_message("u1", 1, "你还记得我喜欢什么吗？")
    await memory_service.process_user_message("u1", 1, "我讨厌狗")

    async with get_db(isolate_test_database) as conn:
        keys = {m.fact_key for m in await crud.list_memories(conn, user_id="u1", character_id=1)}
    assert keys == {"dislike_狗"}


@pytest.mark.parametrize("text", ["我喜欢这样", "我讨厌那样子", "我喜欢这个！", "我不喜欢那种", "我吃不了这么多", "我喜欢他", "我受不了她了", "我最讨厌自己了", "我喜欢这里", "我讨厌那儿", "我喜欢这一切"])
def test_a_like_that_only_points_at_something_is_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


def test_a_like_that_names_what_it_points_at_is_stored(memory_service):
    facts = memory_service.extract_facts_heuristic("我喜欢这个游戏")
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("like_这个游戏", "这个游戏")]


@pytest.mark.parametrize("text,name", [
    ("我的名字叫小明", "小明"), ("我名字叫小明", "小明"), ("我的名字叫做林晓。", "林晓"), ("我名字是阿杰", "阿杰"),
])
def test_my_name_is_said_with_jiao(memory_service, text, name):
    assert _learned_name(memory_service, text) == name


@pytest.mark.parametrize("text", ["你知道我的名字叫什么吗", "我的名字叫什么来着"])
def test_asking_what_my_name_is_learns_no_name(memory_service, text):
    assert _learned_name(memory_service, text) is None


@pytest.mark.parametrize("text", [
    "如果我是老师，我会对你更严格", "假如我是医生", "要是我是医生，我一定治好你", "万一我是医生呢",
    "如果说我是老师呢", "如果有一天我是老师", "如果我叫小明，你会喜欢吗", "假如我讨厌香菜呢", "如果我喜欢猫，你会怎样",
])
def test_a_fact_said_after_if_is_imagined_and_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text,key,value", [
    ("主要是我是学生，没时间", "occupation", "学生"), ("如果你问的话，我是学生", "occupation", "学生"),
    ("如果可以的话叫我小明吧", "player_name", "小明"), ("如果你想知道，我喜欢猫", "like_猫", "猫"),
])
def test_a_fact_after_an_if_clause_has_ended_is_still_stored(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


@pytest.mark.parametrize("text,key,value", [
    ("叫我小明～", "player_name", "小明"), ("我叫小明〜", "player_name", "小明"), ("我叫小明……", "player_name", "小明"),
    ("叫我小明♪", "player_name", "小明"),
    ("我叫小明😊", "player_name", "小明"), ("我叫小明(笑)", "player_name", "小明"), ("叫我小明就好～", "player_name", "小明"),
    ("叫我小明就好😊", "player_name", "小明"), ("我叫❤️小明", "player_name", "小明"), ("我叫☺️😊小明", "player_name", "小明"),
    ("我叫「小明」", "player_name", "小明"), ("我喜欢猫～", "like_猫", "猫"), ("我讨厌香菜…", "dislike_香菜", "香菜"),
    ("我喜欢「孤独摇滚」", "like_孤独摇滚", "孤独摇滚"), ("我喜欢「孤独摇滚」😊", "like_孤独摇滚", "孤独摇滚"),
    ("我喜欢「猫」了", "like_猫", "猫"), ("我喜欢看「孤独摇滚」", "like_看孤独摇滚", "看「孤独摇滚」"),
    ("我喜欢「孤独摇滚」这部番", "like_孤独摇滚这部番", "「孤独摇滚」这部番"),
    ("我喜欢「猫」和「狗」", "like_猫和狗", "「猫」和「狗」"), ("以后一起看「孤独摇滚」", "promise_以后一起看孤独摇滚", "以后一起看「孤独摇滚」"),
    ("我最喜欢🍣了", "like_item", "🍣"), ("我喜欢「🍣」了", "like_item", "🍣"),
    ("我叫Rene\u0301", "player_name", "Rene\u0301"),
])
def test_marks_added_after_a_fact_in_chat_are_not_part_of_it(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


@pytest.mark.parametrize("text,value", [
    ("我是一名程序员，每天都在写代码。", "程序员"), ("我是学生哦", "学生"), ("我是大学生了！", "大学生"), ("我是老师", "老师"),
    ("我是一个学生", "学生"), ("我是个程序员", "程序员"), ("我是一位老师", "老师"), ("我是名医生", "医生"),
    ("我是高中生", "高中生"), ("我是初中生啦", "初中生"), ("我是研究生", "研究生"), ("我是一名护士", "护士"),
    ("我是上班族", "上班族"), ("我是公务员", "公务员"), ("我是一个厨师", "厨师"),
    ("我现在是大学生", "大学生"), ("我也是学生", "学生"), ("我只是个学生啦", "学生"), ("我已经是社畜了", "社畜"),
    ("我是个普通的上班族", "上班族"), ("我是高二学生", "高二学生"), ("我是大一新生", "大一新生"), ("我是打工人", "打工人"),
])
def test_an_occupation_said_on_its_own_is_stored(memory_service, text, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("occupation", value)]


@pytest.mark.parametrize("text", ["我是医生的女儿", "我是学生会主席", "你以为我是老师吗", "我是老师？", "我是一个学生会主席", "我是护士长的朋友",
                                  "我以前是老师", "我不是学生", "我还是学生会的", "我是高二的"])
def test_an_occupation_word_inside_other_words_is_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text,value", [
    ("我是学生哟", "学生"), ("我是学生呗", "学生"), ("我是学生诶", "学生"), ("我是学生耶", "学生"),
    ("我是学生～", "学生"), ("我是学生〜", "学生"), ("我是学生…", "学生"), ("我是学生...我很忙", "学生"),
    ("我是学生😊", "学生"), ("我是学生♪", "学生"), ("我是程序员（笑）", "程序员"), ("我只是个学生啦～", "学生"),
])
def test_an_occupation_followed_by_a_chat_mark_or_particle_is_stored(memory_service, text, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("occupation", value)]


@pytest.mark.parametrize("text", ["我是学生吧", "我是学生哦？", "我是老师?", "我是学生会主席～", "我是医生的女儿😊"])
def test_an_occupation_asked_about_or_inside_other_words_is_still_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text,value", [
    ("我们约定好了周末去看海", "周末去看海"),
    ("我们约定了下周去游乐园", "下周去游乐园"),
    ("以后一起吃饭吧", "以后一起吃饭"),
    ("下次一定要来哦", "下次一定要来"),
    ("这周末一起去酒吧", "这周末一起去酒吧"),
    ("这周末一起去看电影吧！", "这周末一起去看电影"),
    ("答应我好好吃饭", "好好吃饭"),
    ("我们约好了明天见面", "明天见面"),
    ("我们约好周六去游乐园", "周六去游乐园"),
    ("说好了明天一起去看海", "明天一起去看海"),
    ("我们说好了下周一起吃饭哦", "下周一起吃饭"),
    ("下次一起去看电影吧", "下次一起去看电影"), ("我们下次一起去海边", "下次一起去海边"),
    ("周末一起打游戏吧", "周末一起打游戏"), ("改天一起吃饭", "改天一起吃饭"), ("答应我，明天早点睡", "明天早点睡"),
    ("好，说好了明天一起去看海", "明天一起去看海"), ("以后一起吃饭吧～", "以后一起吃饭"),
    ("别忘了这周末一起去看电影", "这周末一起去看电影"), ("不要忘了我们约好了明天见面", "明天见面"),
    ("下周末一起去看海", "下周末一起去看海"),
])
def test_a_promise_keeps_only_what_was_promised(memory_service, text, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(f"promise_{value}", value)]


@pytest.mark.parametrize("text", [
    "我们约定好了。", "我们约定过的", "你答应我的事呢", "答应我好不好", "答应我啦", "以后一起吗？", "以后一起做什么呢", "答应我一件事。", "答应我一个要求",
    "以后一起吧", "我们约好了。", "说好了哦", "说好的事呢",
    "下次一起吧", "下次一起去哪呢", "周末一起要不要去看电影", "答应我，好吗", "答应我，",
    "听说好了很多", "医生说好了就能出院",
    "我周末一起床就刷手机", "周末一起床发现下雨了",
    "如果你答应我，我就去", "你先答应我，我再告诉你",
    "说好了～", "答应我，好吗……",
    "上周末一起去了公园", "上个周末一起吃了火锅",
    "周末一起去看电影吧？", "我们约好了明天见面？", "说好了没", "周末一起干嘛呢",
    "说好了～哦", "以后一起……吧", "说好了哈", "说好了就好",
])
def test_words_that_promise_nothing_are_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text,key,value", [
    ("我好喜欢草莓", "like_草莓", "草莓"), ("我非常喜欢猫", "like_猫", "猫"), ("我真的很喜欢布丁", "like_布丁", "布丁"),
    ("我超喜欢下雨天", "like_下雨天", "下雨天"), ("我特别讨厌香菜", "dislike_香菜", "香菜"),
    ("我真的不喜欢苦瓜", "dislike_苦瓜", "苦瓜"), ("我也很喜欢猫", "like_猫", "猫"),
    ("我有点喜欢猫", "like_猫", "猫"), ("我其实一直很喜欢猫", "like_猫", "猫"), ("我有点讨厌香菜", "dislike_香菜", "香菜"),
    ("我还挺喜欢猫的", "like_猫", "猫"), ("我蛮讨厌香菜的", "dislike_香菜", "香菜"), ("我挺喜欢吃辣的", "like_吃辣", "吃辣"),
])
def test_a_like_said_with_how_much_is_stored(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


def test_a_final_de_stays_part_of_the_like_without_ting(memory_service):
    # 我喜欢吃辣的: 的 makes "spicy food", only 挺/蛮 ... 的 is a closing frame.
    facts = memory_service.extract_facts_heuristic("我喜欢吃辣的")
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("like_吃辣的", "吃辣的")]


@pytest.mark.parametrize("text,key,value", [
    ("我爱吃草莓", "like_吃草莓", "吃草莓"), ("我最爱吃草莓了", "like_吃草莓", "吃草莓"), ("我爱看动漫", "like_看动漫", "看动漫"),
    ("我不爱吃青椒", "dislike_吃青椒", "吃青椒"), ("我喜欢吃的是草莓", "like_吃草莓", "吃草莓"),
    ("我对猫过敏", "dislike_猫", "猫"), ("我对猫毛有点过敏", "dislike_猫毛", "猫毛"), ("我对花粉过敏哦", "dislike_花粉", "花粉"),
])
def test_ai_chi_and_an_allergy_are_stored(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


@pytest.mark.parametrize("text", [
    "我爱你", "我爱猫", "我喜欢吃", "我不爱喝", "我爱吃什么", "我喜欢吃的不是草莓", "我爱吃的才不是草莓", "我对这个不太过敏",
])
def test_a_love_or_allergy_line_that_names_nothing_is_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text,key,value", [
    ("我不太喜欢猫", "dislike_猫", "猫"), ("我不是很喜欢香菜", "dislike_香菜", "香菜"), ("我一点也不喜欢下雨天", "dislike_下雨天", "下雨天"),
    ("我也不太喜欢吃辣", "dislike_吃辣", "吃辣"), ("我不太爱吃青椒", "dislike_吃青椒", "吃青椒"),
])
def test_a_softened_dislike_is_stored(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


def test_a_double_negative_is_not_a_dislike(memory_service):
    assert memory_service.extract_facts_heuristic("我不是不喜欢猫") == []


def test_ting_bare_verb_is_dropped_while_chihe_is_kept(memory_service):
    assert memory_service.extract_facts_heuristic("我挺喜欢吃的") == []
    assert memory_service.extract_facts_heuristic("我蛮爱玩的") == []
    facts = memory_service.extract_facts_heuristic("我喜欢吃喝")
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [("like_吃喝", "吃喝")]


async def test_an_allergy_question_keeps_an_existing_like(memory_service, isolate_test_database):
    assert memory_service.extract_facts_heuristic("我对花粉过敏了吗？") == []
    await memory_service.process_user_message("u1", 1, "我喜欢猫")
    await memory_service.process_user_message("u1", 1, "我对猫过敏吗？")
    async with get_db(isolate_test_database) as conn:
        keys = {m.fact_key for m in await crud.list_memories(conn, user_id="u1", character_id=1)}
    assert keys == {"like_猫"}


def test_allergy_modifiers_and_hedges(memory_service):
    def pairs(text):
        return [(f["fact_key"], f["fact_value"]) for f in memory_service.extract_facts_heuristic(text)]

    assert pairs("我对花粉过敏，我对猫毛也过敏") == [("dislike_花粉", "花粉"), ("dislike_猫毛", "猫毛")]
    assert pairs("我对海鲜非常过敏") == [("dislike_海鲜", "海鲜")]
    assert pairs("我对猫毛有一点过敏") == [("dislike_猫毛", "猫毛")]
    assert pairs("我对猫毛可能过敏") == []
    assert pairs("我对猫毛好像过敏") == []
    assert pairs("我对你说：花生过敏") == []


@pytest.mark.parametrize("text", [
    "我喜欢吃的是", "我喜欢吃的是 草莓", "我爱吃的草莓卖完了", "我喜欢吃的其实根本不是草莓",
])
def test_empty_verb_de_shi_and_relative_clauses_are_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text,key,value", [
    ("我喜欢猫哟", "like_猫", "猫"), ("我讨厌香菜哈", "dislike_香菜", "香菜"), ("我喜欢吃火锅呗", "like_吃火锅", "吃火锅"),
    ("我最喜欢草莓了哟", "like_草莓", "草莓"), ("我讨厌下雨天噢", "dislike_下雨天", "下雨天"), ("我喜欢猫喔", "like_猫", "猫"),
    ("我喜欢猫哈哈哈", "like_猫", "猫"),
    ("我喜欢哈士奇", "like_哈士奇", "哈士奇"), ("我喜欢哈密瓜", "like_哈密瓜", "哈密瓜"), ("我喜欢猫呢", "like_猫", "猫"),
])
def test_a_chat_particle_after_a_like_is_not_part_of_it(memory_service, text, key, value):
    facts = memory_service.extract_facts_heuristic(text)
    assert [(f["fact_key"], f["fact_value"]) for f in facts] == [(key, value)]


@pytest.mark.parametrize("text", ["我也喜欢你哟", "我好喜欢你哈", "我讨厌你哟", "我喜欢你呗", "我最喜欢你了哟"])
def test_a_like_said_to_the_character_with_a_particle_is_not_stored(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []


@pytest.mark.parametrize("text", ["我喜欢你么？", "你觉得我喜欢猫么", "你以为我讨厌你么", "我讨厌香菜么"])
def test_a_preference_question_ending_in_me_is_not_saved_as_one(memory_service, text):
    assert memory_service.extract_facts_heuristic(text) == []
