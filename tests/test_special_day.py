"""The character knows when today is a holiday or a day the player told them about."""

from datetime import date, datetime, timedelta, timezone

import pytest

from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines import special_day
from galgame2voice.services.chat_pipelines.special_day import build_special_day_hint, special_days


@pytest.mark.parametrize(("today", "names"), [
    (date(2026, 12, 24), ["平安夜"]), (date(2026, 12, 22), []), (date(2027, 2, 5), ["除夕"]),
    (date(2027, 2, 6), ["春节"]), (date(2028, 10, 3), ["中秋节"]), (date(2050, 2, 6), []),
])
def test_holidays(today, names):
    assert special_days(today) == names


@pytest.mark.parametrize(("fact", "today"), [
    (("生日", "3月5号"), True), (("生日", "三月五日"), True), (("生日", "2001-03-05"), True), (("生日", "3/5"), True),
    (("妈妈的生日", "03月05日"), True), (("恋爱纪念日", "3月5日"), True),
    (("生日", "3月15日"), False), (("生日", "13月5日"), False), (("生日", "3月"), False), (("生日", "农历3月5日"), False),
    (("面试", "3月5日"), False), (("生日", "十二月五日"), False),
])
def test_noted_days_are_found_however_the_date_is_written(fact, today):
    assert special_days(date(2027, 3, 5), [fact]) == (
        [f"玩家告诉过你的「{fact[0]}：{fact[1]}」（没写是谁的，就是玩家的，不是你的）"] if today else [])


@pytest.mark.parametrize(("value", "day"), [("十月十日", (10, 10)), ("十一月二十三日", (11, 23)), ("二月二十日", (2, 20))])
def test_chinese_numbers(value, day):
    assert len(special_days(date(2027, *day), [("生日", value)])) == 1


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2027, 3, 5, 0, 30, tzinfo=timezone(timedelta(hours=8))).astimezone(tz)


async def _hint(db_path, monkeypatch, *, offset=480, said=("2027-03-04 16:20:00",), character_id=1):
    monkeypatch.setattr(special_day, "datetime", _Clock)
    async with get_db(db_path) as conn:
        await conn.execute("INSERT INTO sessions(id, title) VALUES('s', 't')")
        await conn.executemany(
            "INSERT INTO messages(session_id, role, content_chinese, created_at) VALUES('s', 'user', '早', ?)",
            [(at,) for at in said])
        await conn.execute(
            "INSERT INTO user_memories(user_id, character_id, fact_key, fact_value) VALUES('default_user', 1, '生日', '3月5号')")
        return await build_special_day_hint(conn, "s", "default_user", character_id, offset)


async def test_a_birthday_is_told_on_the_players_own_date(temp_db_path, monkeypatch):
    assert "今天是玩家告诉过你的「生日：3月5号」" in await _hint(temp_db_path, monkeypatch)


async def test_not_in_another_zone_where_it_is_still_the_day_before(temp_db_path, monkeypatch):
    assert await _hint(temp_db_path, monkeypatch, offset=0) is None


async def test_not_without_the_players_clock(temp_db_path, monkeypatch):
    assert await _hint(temp_db_path, monkeypatch, offset=None) is None


async def test_another_character_was_never_told(temp_db_path, monkeypatch):
    assert await _hint(temp_db_path, monkeypatch, character_id=2) is None


async def test_only_the_first_messages_of_the_day_carry_it(temp_db_path, monkeypatch):
    yesterday, today = "2027-03-04 15:59:00", "2027-03-04 16:10:00"
    assert await _hint(temp_db_path, monkeypatch, said=[yesterday] * 9 + [today] * 3)


async def test_later_messages_of_the_day_do_not(temp_db_path, monkeypatch):
    assert await _hint(temp_db_path, monkeypatch, said=["2027-03-04 16:10:00"] * 4) is None
