"""The character asks about a plan the player told them, on its day and when they next talk after it."""

from datetime import date, datetime, timedelta, timezone

import pytest

from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines import due_plan, special_day
from galgame2voice.services.chat_pipelines.due_plan import build_due_plan_hint, plan_date
from galgame2voice.services.memory_service import MemoryService

WEDNESDAY = date(2027, 3, 3)


@pytest.mark.parametrize(("text", "day"), [
    ("面试：明天下午", 4), ("考试：后天", 5), ("搬家：大后天", 6), ("聚会：周六", 6), ("复查：星期三", 3),
    ("体检：周二", 9), ("出差：下周一", 8), ("爬山：这周末", 6), ("演唱会：下周末", 13), ("旅行：下下周五", 19),
    ("考试：3月12号", 12), ("面试：三月五日", 5),
])
def test_the_day_is_counted_from_when_it_was_said(text, day):
    assert plan_date(text, WEDNESDAY) == date(2027, 3, day)


@pytest.mark.parametrize("text", [
    "工作：程序员", "习惯：每周六打球", "健身：一周三次", "生日：3月5号", "感冒：昨天开始", "旅行：3月1号", "考试：2月30号", "面试：明天的取消了",
])
def test_no_plan(text):
    assert plan_date(text, WEDNESDAY) is None


@pytest.mark.parametrize(("text", "day"), [
    ("考试：25号考试", (12, 25)), ("考试：这个月二十八号", (12, 28)), ("面试：下个月3号面试", (1, 3)), ("交稿：3号交", (1, 3)),
    ("体检：三天后体检", (12, 26)), ("搬家：两周后搬家", (1, 6)), ("旅行：10天以后出发", (1, 2)), ("出差：月底出差", (12, 31)),
    ("出差：下个月底", (1, 31)), ("旅行：圣诞节去北京", (12, 25)), ("旅行：元旦去上海玩", (1, 1)), ("回家：过年回家", (2, 6)),
    ("约会：平安夜看电影", (12, 24)), ("旅行：除夕前到家", (2, 5)),
])
def test_other_ways_to_name_a_day(text, day):
    assert plan_date(text, date(2026, 12, 23)) == date(2027 if day[0] < 12 else 2026, *day)


@pytest.mark.parametrize("text", [
    "住处：3号楼", "通勤：坐10号线", "电话：138号段", "考试：3号考完了", "考试：这个月3号", "排名：第25号", "旅行：国庆去了北京", "考试：下个月31号",
])
def test_a_number_or_a_day_gone_by_is_no_plan(text):
    assert plan_date(text, date(2027, 1, 23) if "31" in text else date(2026, 12, 23)) is None


def test_a_date_in_the_new_year():
    assert plan_date("面试：1月4号", date(2026, 12, 30)) == date(2027, 1, 4)


@pytest.mark.parametrize(("fact", "ago", "told"), [
    ("聚会：明晚七点", 1, "「聚会：昨天晚七点」，已经过去了"), ("出差：这周六", 0, "「出差：今天」"), ("旅行：下下周五出发", 2, "「旅行：前天出发」，已经过去了"),
    ("体检：三天后体检", 1, "「体检：昨天体检」，已经过去了"), ("考试：25号考试", 0, "「考试：25号考试」，就是今天"),
    ("考试：3月12号", 0, "「考试：3月12号」，就是今天"), ("考试：3月12号", 4, "「考试：3月12号」，就是4天前，已经过去了"),
])
def test_it_is_retold_from_today(fact, ago, told):
    assert due_plan._retell(fact, ago) == told


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2027, 3, 5, 9, 0, tzinfo=timezone(timedelta(hours=8))).astimezone(tz)


async def _hint(db_path, monkeypatch, *, noted, value="明天下午", talked=(), offset=480, character_id=1, category="fact"):
    monkeypatch.setattr(due_plan, "datetime", _Clock)
    async with get_db(db_path) as conn:
        await conn.execute(
            "INSERT INTO voice_profiles(id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)"
            " VALUES(901, '夏目', '', '', '', '')")
        await conn.execute("INSERT INTO sessions(id, voice_profile_id) VALUES('s', 901)")
        await conn.executemany(
            "INSERT INTO messages(session_id, role, content_chinese, created_at) VALUES('s', 'user', '早', ?)",
            [(at,) for at in talked])
        await conn.execute(
            "INSERT INTO user_memories(user_id, character_id, category, fact_key, fact_value, updated_at)"
            " VALUES('default_user', 901, ?, '面试', ?, ?)", (category, value, noted))
        return await build_due_plan_hint(conn, "s", "default_user", 901 if character_id == 1 else 902, offset)


@pytest.mark.parametrize(("noted", "talked", "words"), [
    ("2027-03-04 10:00:00", ["2027-03-04 10:00:00"], "「面试：今天下午」。"),
    ("2027-03-03 10:00:00", ["2027-03-03 10:00:00"], "「面试：昨天下午」，已经过去了"),
    ("2027-03-03 10:00:00", ["2027-03-04 03:00:00"], "「面试：昨天下午」，已经过去了"),
    ("2027-02-27 10:00:00", ["2027-02-27 10:00:00"], "「面试：5天前下午」，已经过去了"),
])
async def test_it_is_brought_up_on_the_day_or_at_the_next_talk(temp_db_path, monkeypatch, noted, talked, words):
    assert words in await _hint(temp_db_path, monkeypatch, noted=noted, talked=talked)


@pytest.mark.parametrize("case", [
    {"noted": "2027-03-05 00:30:00"},  # said this morning
    {"noted": "2027-03-04 10:00:00", "value": "后天"},  # still to come
    {"noted": "2027-03-01 10:00:00", "talked": ["2027-03-04 10:00:00"]},  # they have talked since
    {"noted": "2027-02-10 10:00:00"},  # long gone
    {"noted": "2027-03-04 10:00:00", "talked": ["2027-03-05 00:10:00"] * 4},  # well into today's chat
    {"noted": "2027-03-04 10:00:00", "offset": None},
    {"noted": "2027-03-04 10:00:00", "character_id": 2},
    {"noted": "2027-03-04 10:00:00", "category": "preference"},
])
async def test_it_is_left_alone(temp_db_path, monkeypatch, case):
    assert await _hint(temp_db_path, monkeypatch, **case) is None


async def test_a_plan_kept_from_a_real_reply_reads_as_the_player_said_it(temp_db_path, monkeypatch):
    """Notes are stored under keys of their own, which are nothing to show the model."""
    monkeypatch.setattr(due_plan, "datetime", _Clock)
    said = "明天下午面试，还有我生日是3月5号"
    kept = await MemoryService(temp_db_path).save_reply_notes("default_user", 1, {"面试": "明天下午", "生日": "3月5号"}, said)
    assert len(kept) == 2
    async with get_db(temp_db_path) as conn:
        await conn.execute("UPDATE user_memories SET updated_at = '2027-03-04 10:00:00'")
        plan = await build_due_plan_hint(conn, "s", "default_user", 1, 480)
        monkeypatch.setattr(special_day, "datetime", _Clock)
        birthday = await special_day.build_special_day_hint(conn, "s", "default_user", 1, 480)
    assert "【玩家说过的安排】「面试：今天下午」。" in plan
    assert "玩家告诉过你的「生日：3月5号」" in birthday
