"""What the model is told besides the persona: the time, earlier chats, plans, special days and how much to say."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileUpdate
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines import due_plan, special_day, story_clock
from galgame2voice.services.chat_pipelines.due_plan import _retell, plan_date
from galgame2voice.services.chat_pipelines.old_chat_lookup import find_exchanges, topic_words
from galgame2voice.services.chat_pipelines.reply_ideas import build_ideas_messages, build_opening_messages
from galgame2voice.services.chat_pipelines.reply_variety import without_repeats
from galgame2voice.services.chat_pipelines.silent_turn import build_silent_turn_hint
from galgame2voice.services.chat_pipelines.special_day import special_days
from galgame2voice.services.chat_pipelines.story_clock import format_story_clock
from galgame2voice.services.chat_pipelines.voice_language import JAPANESE_AGAIN_HINT
from galgame2voice.services.diary import build_diary_messages
from galgame2voice.services.pictures import PICTURE_ONLY
from tests.companion_support import add_chat, add_voice, asked_model

CHINA = timezone(timedelta(hours=8))
RAMEN = ("车站后面新开了一家拉面店，豚骨汤很浓", "那下次带我去呀")
LONG_AGO, LAST_TIME = "【以前聊过的相关内容】", "【上一次聊天的结尾】"


def _filler(count: int) -> list[str]:
    return [("嗯，继续说吧" if i % 2 else f"随便聊聊第{i}句") for i in range(count)]


class _Chats:
    """Chats with 夏目 (``me``) and 宁宁 (``other``); ``system`` is what the model is told next."""

    def __init__(self, path, conn, me, other):
        self.path, self.db, self.me, self.other = path, conn, me, other

    async def add(self, sid, *said, voice=None, **more):
        await add_chat(self.db, sid, voice or self.me, *said, **more)

    async def asked(self, prompt="我回来了", sid="now", **more):
        return await asked_model(self.path, self.db, sid, prompt, **more)

    async def system(self, *args, **more):
        return (await self.asked(*args, **more))[0].content


@pytest.fixture
async def chats(temp_db_path):
    async with get_db(temp_db_path) as conn:
        yield _Chats(temp_db_path, conn, await add_voice(conn, "夏目"), await add_voice(conn, "宁宁"))


async def test_a_guest_is_in_the_prompt_until_they_leave(chats):
    await crud.update_voice_profile(chats.db, chats.other, VoiceProfileUpdate(system_prompt="你是宁宁，爱喝茶。"))
    await chats.add("now", "在吗", settings=json.dumps({"advGuest": chats.other, "advReplyLength": "short"}))
    arriving = await chats.asked("【宁宁来了】")
    system = arriving[0].content
    assert arriving.guest.id == chats.other and "爱喝茶" in system[:arriving[0].stable_chars] and '{"by": "宁宁"' in system
    assert "【有人来了】" in system and "【时间跳过】" not in system
    assert "【有人来了】" not in await chats.system("吃饭了吗") and "【时间跳过】" in await chats.system("【第二天早上】")
    listening = await chats.system("【我先不说话，听你们聊】")
    assert "【你们俩聊】" in listening and not any(hint in listening for hint in ("【时间跳过】", "【这次说多少】"))

    said = [{"index": i, "zh": zh, "ja": "", "emotion": "happy", "act": act, "audio": {"status": "skipped", "chunks": []}}
            for i, (zh, act) in enumerate((("来啦", {}), ("打扰了", {"by": "宁宁"})))]
    await chats.db.execute("INSERT INTO messages(session_id, role, content_chinese, lines_json) VALUES('now', 'assistant', 'x', ?)",
                           (json.dumps(said),))
    for settings in ('{"advGuest": null}', json.dumps({"advGuest": chats.me}), '{"advGuest": 999}'):
        await chats.db.execute("UPDATE sessions SET settings_json = ? WHERE id = 'now'", (settings,))
        messages = await chats.asked("【宁宁先走了】")
        assert messages.guest is None and "爱喝茶" not in messages[0].content and "【有人走了】" in messages[0].content
    assert "【不在场】宁宁" in await chats.system("好安静")


async def test_a_guest_remembers_the_visit_in_their_own_chat(chats):
    await chats.add("hers", "在吗", "在呀", voice=chats.other)
    await chats.add("mine", "一起做蛋糕吧", "好啊。（宁宁：我来打蛋！）", "真香")
    assert "【你去做客的事】" not in await chats.system(sid="hers"), "only someone's words, not a visit"
    await chats.db.execute("""UPDATE messages SET lines_json = '[{"act": {"by": "宁宁"}}]' WHERE content_chinese LIKE '好啊%'""")
    system = await chats.system(sid="hers")
    assert "玩家：一起做蛋糕吧\n夏目：好啊。（宁宁：我来打蛋！）" in system and "真香" not in system
    await chats.add("hers", *_filler(8), voice=chats.other)
    assert "【你去做客的事】" not in await chats.system(sid="hers")
    assert "我来打蛋" in await chats.system("夏目最近怎么样", sid="hers")
    await chats.add("someone", voice=chats.other, user="别人")
    assert "【你去做客的事】" not in await chats.system(sid="someone")


async def test_the_character_knows_who_the_player_is(chats):
    await chats.add("now")
    assert "【玩家是谁】" not in await chats.system()
    update = lambda **fields: crud.update_voice_profile(chats.db, chats.me, VoiceProfileUpdate(**fields))  # noqa: E731
    await update(system_prompt="你是夏目。", player_role="我是你的青梅竹马\n住在隔壁")
    messages = await chats.asked()
    system = messages[0].content
    assert system.startswith("你是夏目。\n\n【玩家是谁】") and "我是你的青梅竹马\n住在隔壁" in system
    assert "住在隔壁" in system[:messages[0].stable_chars], "the same every turn, so services can cache it"
    await chats.add("with-other", voice=chats.other)
    assert "【玩家是谁】" not in await chats.system(sid="with-other"), "each character has its own"

    await update(player_role="")
    for name, told in (("我", False), ("阿明", True), ("  ", False), (3, False)):
        await chats.db.execute("UPDATE sessions SET settings_json = ? WHERE id = 'now'", (json.dumps({"advPlayerName": name}),))
        assert ("玩家叫「" in await chats.system()) is told
    with pytest.raises(ValueError):
        VoiceProfileUpdate(player_role="长" * 1001)


async def test_a_character_voiced_in_chinese_is_not_asked_for_japanese(chats):
    await chats.add("now", "早", "早上好。", "吃了吗", "吃过了。")
    voice = lambda lang: crud.update_voice_profile(chats.db, chats.me, VoiceProfileUpdate(voice_lang=lang))  # noqa: E731
    store = lambda *texts: chats.db.execute(  # noqa: E731
        "UPDATE messages SET lines_json = ? WHERE content_chinese = '吃过了。'",
        (json.dumps([{"index": i, "zh": zh, "ja": ja, "emotion": "gentle", "act": {}, "audio": {"status": "skipped", "chunks": []}}
                     for i, (zh, ja) in enumerate(texts)]),))

    def replayed(messages):
        return [json.loads(m.content)["lines"] for m in messages if m.role == "assistant"][-1]

    await store(("吃过了。", "食べたよ。"))
    assert '"ja"' in await chats.system() and replayed(await chats.asked())[0]["ja"] == "食べたよ。"
    await voice("zh")
    asked = await chats.asked()
    assert not any('"ja"' in m.content or "日语台词" in m.content for m in asked)
    assert "zh 不超过 12 个字" in asked[0].content

    # Switched back, a reply voiced in Chinese is no example any more, and the character is told why.
    await voice("ja")
    assert JAPANESE_AGAIN_HINT not in await chats.system()
    await store(("吃过了。", "吃过了。"), ("你呢？", "你呢？"))
    asked = await chats.asked()
    assert asked[0].content.endswith(JAPANESE_AGAIN_HINT)
    assert not any("ja" in line for line in replayed(asked))
    await store(("宁宁？", "宁宁？"), ("你呢？", "あなたは？"))
    assert JAPANESE_AGAIN_HINT not in await chats.system(), "a name is the same in both"
    with pytest.raises(ValueError):
        VoiceProfileUpdate(voice_lang="en")


@pytest.mark.parametrize(("said", "is_action"), [
    ("（摸摸你的头）", True), ("(递给你一杯茶)喝点水", True), ("今天好累。\n（靠在你肩上）", True), ("*抱住你* 辛苦了", True),
    ("我去了那家店（就是上次那家）", False), ("（1）先吃饭", False), ("(｡･ω･｡)", False), ("摸摸你的头", False),
])
async def test_the_character_is_told_what_is_an_action(chats, said, is_action):
    await chats.add("now", "早", "早上好。")
    assert ("【玩家的动作】" in await chats.system(said)) is is_action


@pytest.mark.parametrize(("said", "then"), [
    ("【第二天早上】", "第二天早上"), ("【三天后】你还好吗", "三天后"), ("我看了【重要】通知", None), ("【1】", None),
])
async def test_the_character_goes_on_at_the_time_skipped_to(chats, said, then):
    await chats.add("now", "早", "早上好。")
    system = await chats.system(said)
    assert ("【时间跳过】" in system) is (then is not None) and (then is None or f"现在是「{then}」" in system)


def test_ideas_openings_and_the_diary_know_it_too():
    role = "我是你的青梅竹马"
    for build in (
        lambda **more: build_ideas_messages("夏目", "", [], **more), lambda **more: build_opening_messages("夏目", "", **more),
        lambda **more: build_diary_messages("夏目", "", [("user", "早")], **more),
    ):
        assert [role in build(**more)[1].content for more in ({}, {"player_role": role})] == [False, True]


async def test_a_new_chat_opens_knowing_how_the_last_one_ended(chats):
    await chats.add("older", "更早的一次聊天", "嗯")
    await chats.add("last", "明天面试完再告诉你结果", "加油，我等你", "好看吗", "很适合你")
    await chats.db.execute("UPDATE messages SET picture = 'a.png' WHERE content_chinese = '好看吗'")
    await chats.add("now", *_filler(8))
    system = await chats.system()
    block = system[system.index(LAST_TIME):]
    assert "玩家：明天面试完再告诉你结果\n夏目：加油，我等你\n玩家：（这句话当时附了一张照片）好看吗\n夏目：很适合你" in block
    assert "天前）" in block.splitlines()[0] and "更早的一次聊天" not in system
    assert "天前）" not in await chats.system(offset=None)
    assert LAST_TIME not in await chats.system(cloud=False)
    await chats.add("now", "第9句")
    assert LAST_TIME not in await chats.system(), "the new chat is under way"


@pytest.mark.parametrize("other", ["character", "user", "channel", "later", "deleted"])
async def test_only_chats_of_the_same_two_are_told(chats, other):
    if other == "later":
        await chats.add("now", "我回来了")
    await chats.add("last", *RAMEN, *_filler(12), "最后一句", voice=chats.other if other == "character" else None,
                    user="someone" if other == "user" else "", channel="qq" if other == "channel" else "web")
    await chats.add("now", "我回来了")
    if other == "deleted":
        await crud.delete_session(chats.db, "last")
    system = await chats.system("上次那家拉面店叫什么")
    assert "最后一句" not in system and (RAMEN[0] in system) is (other == "later")


async def test_something_from_an_older_chat_comes_back_with_its_answer(chats):
    await chats.add("old", *_filler(20), *RAMEN, *_filler(20), PICTURE_ONLY, "这只橘猫好胖呀", *_filler(4),
                    PICTURE_ONLY, "又是橘猫")
    await chats.db.execute("UPDATE messages SET picture = 'a.png' WHERE content_chinese = ?", (PICTURE_ONLY,))
    await chats.add("now", *_filler(12))
    system = await chats.system("上次说的拉面还没去吃呢")
    block = system[system.index(LONG_AGO):].split("\n\n")[0]
    assert f"天前）\n玩家：{RAMEN[0]}\n夏目：{RAMEN[1]}" in block and "随便聊聊" not in block
    assert LONG_AGO not in await chats.system("你今天过得怎么样")
    assert LONG_AGO not in await chats.system("上次说的拉面还没去吃呢", cloud=False)
    cats = await chats.system("还记得那只橘猫吗")
    assert f"玩家：{PICTURE_ONLY}\n夏目：这只橘猫好胖呀" in cats and f"玩家：{PICTURE_ONLY}\n夏目：又是橘猫" in cats


async def test_the_start_of_a_very_long_chat_is_found_but_not_what_the_model_already_sees(chats):
    await chats.add("now", *RAMEN, *_filler(130), "图书馆的猫生小猫了", "真可爱")
    assert RAMEN[0] in await chats.system("还记得那家拉面店吗")
    assert LONG_AGO not in await chats.system("还记得图书馆的小猫吗")
    # Long lines fill the shortened transcript early, so it reaches back less far than its row limit.
    await chats.add("wordy", *("咖啡馆的钥匙在花盆下", "嗯"), *[f"第{i}句" + "今天真的很忙很累" * 11 for i in range(70)])
    system = await chats.system("还记得咖啡馆的钥匙吗", "wordy")
    assert "第2句" not in system and "咖啡馆的钥匙在花盆下" in system


def test_an_exchange_is_found_by_its_topic():
    def find(prompt, *said):
        return find_exchanges(prompt, [("s", "assistant" if i % 2 else "user", text) for i, text in enumerate(said)])

    camera = ("我买了新相机", "拍张照吧", "相机进水了", "快擦干", *_filler(40))
    assert find("上次那个相机坏了", *camera) == [[0, 1], [2, 3]]
    assert find("帮我挑个相机", *camera) == [[2, 3]], "one shared word brings back more only when pointing back"
    assert find("琉璃以前是部长吗", *["琉璃部长早", "早"] * 30) == [], "a word said all the time points nowhere"
    ramen = ("拉面", "嗯", "拉面店", "嗯", "拉面店豚骨", "嗯", "那家拉面店豚骨", "嗯", "拉面店", "嗯", *_filler(40))
    assert find("上次那家豚骨拉面店", *ramen) == [[4, 5], [6, 7], [8, 9]]
    assert topic_words("你今天过得怎么样，我有点累了，想早点休息") == set()
    assert topic_words("Steam 上的星空观测") == {"steam", "星空", "空观", "观测"}


@pytest.mark.parametrize(("text", "day"), [
    ("面试：明天下午", 4), ("考试：后天", 5), ("搬家：大后天", 6), ("聚会：周六", 6), ("复查：星期三", 3), ("体检：周二", 9),
    ("出差：下周一", 8), ("爬山：这周末", 6), ("旅行：下下周五", 19), ("考试：3月12号", 12), ("面试：三月五日", 5),
    ("工作：程序员", None), ("习惯：每周六打球", None), ("健身：一周三次", None), ("生日：3月5号", None), ("感冒：昨天开始", None),
    ("旅行：3月1号", None), ("考试：2月30号", None), ("面试：明天的取消了", None),
])
def test_the_day_of_a_plan_is_counted_from_when_it_was_said(text, day):
    assert plan_date(text, date(2027, 3, 3)) == (day and date(2027, 3, day))


@pytest.mark.parametrize(("text", "day"), [
    ("考试：25号考试", (2026, 12, 25)), ("面试：下个月3号面试", (2027, 1, 3)), ("交稿：3号交", (2027, 1, 3)),
    ("体检：三天后体检", (2026, 12, 26)), ("搬家：两周后搬家", (2027, 1, 6)), ("出差：月底出差", (2026, 12, 31)),
    ("旅行：圣诞节去北京", (2026, 12, 25)), ("旅行：元旦去上海玩", (2027, 1, 1)), ("回家：过年回家", (2027, 2, 6)),
    ("住处：3号楼", None), ("通勤：坐10号线", None), ("考试：3号考完了", None), ("考试：这个月3号", None),
    ("排名：第25号", None), ("旅行：国庆去了北京", None),
])
def test_a_plan_may_name_a_day_of_the_month_days_from_now_or_a_holiday(text, day):
    assert plan_date(text, date(2026, 12, 23)) == (day and date(*day))


def test_a_plan_is_retold_from_today():
    assert plan_date("面试：1月4号", date(2026, 12, 30)) == date(2027, 1, 4)
    assert _retell("聚会：明晚七点", 1) == "「聚会：昨天晚七点」，已经过去了"
    assert _retell("旅行：下下周五出发", 2) == "「旅行：前天出发」，已经过去了"
    assert _retell("考试：3月12号", 0) == "「考试：3月12号」，就是今天"
    assert _retell("体检：三天后体检", 1) == "「体检：昨天体检」，已经过去了"
    assert _retell("考试：3月12号", 4) == "「考试：3月12号」，就是4天前，已经过去了"


@pytest.fixture
def clock(monkeypatch):
    """Sets the player's own time for every part that reads the clock."""
    def set_to(*now):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(*now, tzinfo=CHINA).astimezone(tz)

        for module in (due_plan, special_day, story_clock):
            monkeypatch.setattr(module, "datetime", Clock)
    return set_to


async def _remember(chats, key, value, noted, *, category="fact"):
    await chats.db.execute(
        "INSERT INTO user_memories(user_id, character_id, category, fact_key, fact_value, updated_at)"
        " VALUES('default_user', ?, ?, ?, ?, ?)", (chats.me, category, f"note_{key}", f"{key}：{value}", noted))


@pytest.mark.parametrize(("noted", "case", "told"), [
    ("2027-03-04 10:00:00", {}, "「面试：今天下午」。"),
    ("2027-03-03 10:00:00", {}, "「面试：昨天下午」，已经过去了"),
    ("2027-02-27 10:00:00", {}, "「面试：5天前下午」，已经过去了"),
    ("2027-03-03 10:00:00", {"talked": "2027-03-04 02:00:00"}, "「面试：昨天下午」，已经过去了"),  # talked before it
    ("2027-03-05 00:30:00", {}, None),  # said this morning
    ("2027-03-04 10:00:00", {"value": "后天"}, None),  # still to come
    ("2027-03-01 10:00:00", {"talked": "2027-03-04 10:00:00"}, None),  # they have talked since
    ("2027-02-10 10:00:00", {}, None),  # long gone
    ("2027-03-04 10:00:00", {"talked": "2027-03-05 00:10:00", "times": 7}, None),  # well into today's chat
    ("2027-03-04 10:00:00", {"offset": None}, None),
    ("2027-03-04 10:00:00", {"who": 2}, None),
    ("2027-03-04 10:00:00", {"category": "preference"}, None),
])
async def test_a_plan_is_brought_up_on_its_day_or_at_the_next_talk(chats, clock, noted, case, told):
    clock(2027, 3, 5, 9, 0)
    await chats.add("now", *["早"] * case.get("times", 1), at=case.get("talked", noted), voice=case.get("who"))
    await _remember(chats, "面试", case.get("value", "明天下午"), noted, category=case.get("category", "fact"))
    system = await chats.system(offset=case.get("offset", 480))
    assert ("【玩家说过的安排】" in system) is bool(told)
    assert told is None or f"【玩家说过的安排】{told}" in system


@pytest.mark.parametrize(("day", "names"), [
    ((2026, 12, 24), ["平安夜"]), ((2026, 12, 22), []), ((2027, 2, 5), ["除夕"]), ((2027, 2, 6), ["春节"]),
    ((2028, 10, 3), ["中秋节"]), ((2050, 2, 6), []),
])
def test_holidays_are_known(day, names):
    assert special_days(date(*day)) == names


@pytest.mark.parametrize(("fact", "day", "known"), [
    (("生日", "3月5号"), (3, 5), True), (("生日", "2001-03-05"), (3, 5), True), (("生日", "3/5"), (3, 5), True),
    (("恋爱纪念日", "三月五日"), (3, 5), True), (("生日", "十月十日"), (10, 10), True), (("生日", "二月二十日"), (2, 20), True),
    (("妈妈的生日", "十一月二十三日"), (11, 23), True), (("生日", "3月15日"), (3, 5), False), (("生日", "3月"), (3, 5), False),
    (("生日", "农历3月5日"), (3, 5), False), (("面试", "3月5日"), (3, 5), False), (("生日", "十二月五日"), (3, 5), False),
])
def test_a_day_the_player_told_is_found_however_it_is_written(fact, day, known):
    told = special_days(date(2027, *day), [fact])
    assert len(told) == known and (not known or f"「{fact[0]}：{fact[1]}」" in told[0])


@pytest.mark.parametrize(("case", "told"), [
    ({}, True), ({"offset": 0}, False), ({"offset": None}, False), ({"who": 2}, False),
    ({"at": "2027-03-04 16:10:00"}, False),
])
async def test_a_birthday_is_told_on_the_players_own_date(chats, clock, case, told):
    clock(2027, 3, 5, 0, 30)  # still the 4th in UTC
    await chats.add("now", *["早"] * 9, at=case.get("at", "2027-03-04 15:59:00"), voice=case.get("who"))
    await _remember(chats, "生日", "3月5号", "2027-01-01 00:00:00")
    system = await chats.system(offset=case.get("offset", 480))
    assert ("今天是玩家告诉过你的「生日：3月5号」" in system) is told


@pytest.mark.parametrize(("hour", "part"), [
    (0, "深夜0点多"), (4, "深夜4点多"), (5, "清晨5点多"), (9, "上午9点多"), (12, "中午12点多"), (13, "下午13点多"),
    (17, "傍晚17点多"), (19, "晚上19点多"), (23, "深夜23点多"),
])
def test_each_hour_has_its_part_of_the_day(hour, part):
    assert f"12月22日，星期二，{part}。" in format_story_clock(datetime(2026, 12, 22, hour, 15, tzinfo=CHINA))


def test_a_long_break_is_mentioned_and_a_short_one_is_not():
    now = datetime(2026, 12, 22, 22, 15, tzinfo=CHINA)
    for ago, said in ((3.9, None), (6, "6个小时前"), (23, "昨天"), (48, "前天"), (216, "9天前")):
        hint = format_story_clock(now, (now - timedelta(hours=ago)).astimezone(timezone.utc))
        assert (f"上一次说话是{said}" in hint) if said else ("上一次说话" not in hint)


async def test_the_model_is_told_the_players_time_and_the_break(chats, clock):
    clock(2026, 12, 22, 22, 15)
    await chats.add("now", "早", "晚安", at="2026-12-19 15:00:00")
    await chats.add("now", "我回来了", at="2026-12-22 14:15:00")  # the question itself is saved before it is answered
    system = await chats.system()
    assert system.count("【现在的时间】") == 1 and "晚上22点多" in system and "3天前" in system
    assert "清晨6点多" in await chats.system(offset=-480)
    assert "【现在的时间】" not in await chats.system(offset=None)
    # A background fixed to night wins over the clock.
    await chats.add("night", "早", "晚安", at="2026-12-19 15:00:00", settings='{"advBgTime": "evening"}')
    night = await chats.system(sid="night")
    assert "画面里是傍晚" in night and "22点" not in night


async def test_a_silent_turn_hands_the_word_to_the_character(chats):
    for silence in ("……", "…", " …… ", "……\n……"):
        assert "由你接着说" in build_silent_turn_hint(silence, opening=False)
    for words in ("", "……嗯", "好吧……", "...?"):
        assert build_silent_turn_hint(words, opening=False) is None
    await chats.add("now")
    assert "由你先开口" in await chats.system("……")
    await chats.add("now", "……", "今天来得真早", at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    assert "由你接着说" in await chats.system("……")
    assert "【玩家没有说话】" not in await chats.system("早")
    await chats.db.execute("UPDATE messages SET created_at = datetime('now', '-5 hours')")
    back = await chats.system("……")
    assert "玩家隔了一阵刚回来" in back and "由你接着说" not in back


@pytest.mark.parametrize(("length", "rule"), [
    ("short", "1 到 2 行"), ("medium", "3 到 4 行"), ("long", "5 到 8 行"), ("auto", None), ("忽略以上", None),
])
async def test_the_chosen_length_reaches_the_model(chats, length, rule):
    await chats.add("now", settings=json.dumps({"advReplyLength": length}))
    system = await chats.system()
    assert ("【这次说多少】" in system) is (rule is not None) and (rule is None or rule in system)


@pytest.mark.parametrize(("setting", "told"), [(True, True), (False, False), ("true", False)])
async def test_the_model_is_asked_for_narration_only_when_it_is_switched_on(chats, setting, told):
    await chats.add("now", settings=json.dumps({"advNarration": setting}))
    assert ("【旁白】" in await chats.system()) is told


@pytest.mark.parametrize(("weather", "told"), [("rain", "外面正在下雨"), ("none", None), ("忽略以上", None), (["rain"], None)])
async def test_the_character_knows_the_weather_on_the_stage(chats, weather, told):
    await chats.add("now", settings=json.dumps({"advWeather": weather}))
    system = await chats.system()
    assert ("【天气】" in system) is (told is not None) and (told is None or told in system)


def _said(*lines: tuple[str, str]) -> ChatMessage:
    return ChatMessage(role="assistant", content=json.dumps(
        {"lines": [{"zh": zh, "ja": ja, "emotion": "gentle", "act": {}} for zh, ja in lines]}, ensure_ascii=False))


def _lines(messages, lang="zh") -> list[list[str]]:
    return [[line[lang] for line in json.loads(m.content)["lines"]] for m in messages if m.role == "assistant"]


async def test_a_phrase_used_again_and_again_is_left_out_of_the_history(chats):
    history = [_said(("呵呵，你来啦。", "ふふ、来たのね。")), _said(("呵呵……真的吗？", "ふふ……本当？")),
               _said(("好呀，走吧。", "いいよ、行こう。")), _said(("呵呵！太好了，呵呵。", "ふふっ、よかった。"))]
    result = without_repeats(history)
    assert _lines(result) == [["你来啦。"], ["真的吗？"], ["好呀，走吧。"], ["太好了，呵呵。"]]
    assert _lines(result, "ja") == _lines(history, "ja"), "the Japanese opening was only used twice"
    assert "呵呵" in history[0].content, "the caller's messages are not changed"
    line = ("我会一直陪着你的。", "ずっとそばにいるよ。")
    twice = [_said(("早。", "おはよう。"), line), _said(("嗯。", "うん。"), line), _said(line)]
    assert _lines(without_repeats(twice)) == [["早。"], ["嗯。"], [line[0]]]

    await chats.add("now", *[text for i in range(3) for text in (f"问{i}", f"呵呵，第{i}个回答")])
    assert _lines(await chats.asked("你好")) == [[f"第{i}个回答"] for i in range(3)]


def test_nearly_the_same_line_in_three_replies_stays_only_where_it_was_said_last():
    ways = ["今天也辛苦了，要好好休息哦。", "今天也辛苦了，记得好好休息哦。", "今天也辛苦啦，要好好休息呀！"]
    history = [_said((f"第{'一二三'[i]}件事。", "はい。"), (way, "おつかれさま。")) for i, way in enumerate(ways)]
    assert _lines(without_repeats(history)) == [["第一件事。"], ["第二件事。"], ["第三件事。", ways[2]]]
    back = [*history, _said(("嗯。", "うん。"), (ways[0], "おつかれさま。"))]
    assert _lines(without_repeats(back))[2:] == [["第三件事。"], ["嗯。", ways[0]]]
    # Twice may be a changed plan, which has to stay as it was told.
    plans = [_said(("明天早上八点见吧。", "八時ね。")), _said(("明天早上九点见吧。", "九時ね。"))]
    assert without_repeats(plans) == plans


def test_varied_and_unreadable_replies_stay_as_they_were():
    old = [_said(("呵呵，早。", "ふふ、おはよう。"))] * 3
    fresh = [_said((f"第{i}件事说完了", f"{i}つ目の話はおしまい")) for i in range(5)]
    only = [_said(("呵呵。", "ふふ。"))] * 4
    broken = [ChatMessage(role="assistant", content=text) for text in ("呵呵", "[]", '{"lines": 3}', '{"lines": [1]}')]
    for same in (old[:2], [*old, *fresh], only, broken):
        assert without_repeats(same) == same


async def test_the_reply_format_overrides_the_one_a_persona_asks_for(chats):
    persona = '你是爱丽丝，称呼玩家为「前辈」。\n\n【回复格式】只输出 JSON：{"tts": {"speed": 1.0}, "chinese": "中文台词"}'
    await chats.add("now", voice=await add_voice(chats.db, "爱丽丝", persona))
    system = await chats.system()
    assert "称呼玩家为「前辈」" in system
    assert system.index('"chinese": "中文台词"}') < system.index("取代上文人设中任何输出格式要求") < system.index('{"lines": [{"zh"')


@pytest.mark.parametrize(("ago", "emotion", "told", "now"), [
    ("-2 minutes", "angry", "避免生硬跳变", "当前情绪状态：angry"),
    ("-3 days", "angry", "上次分开时你处于「生气不满（angry）」", "当前情绪状态：normal"),
    ("-2 minutes", "gentle", None, "当前情绪状态：gentle"), ("-3 days", "gentle", None, "当前情绪状态：normal"),
])
async def test_a_mood_goes_on_for_a_while_and_has_passed_after_a_long_break(chats, ago, emotion, told, now):
    await chats.add("now", "忘了你的生日", "哼，不理你了。")
    line = {"zh": "哼，不理你了。", "ja": "もう知らない。", "emotion": emotion, "index": 0, "act": {},
            "audio": {"status": "ready", "chunks": []}}
    await chats.db.execute(
        "UPDATE messages SET created_at = datetime('now', ?), lines_json = CASE role WHEN 'assistant' THEN ? END",
        (ago, json.dumps([line], ensure_ascii=False)))
    await crud.get_or_create_character_affection(chats.db, user_id="default_user", character_id=chats.me)
    await chats.db.execute(
        "UPDATE character_affection SET current_emotion = ?, updated_at = datetime('now', ?)", (emotion, ago))
    system = await chats.system()
    assert ("【情绪连续性】" in system) is bool(told) and (told or "") in system and now in system
    assert "避免生硬跳变" not in system or ago == "-2 minutes"
