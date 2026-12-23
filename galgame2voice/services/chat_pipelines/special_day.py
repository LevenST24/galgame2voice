"""Tells the character when today is a holiday, or a birthday or anniversary the player told them about."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone

import aiosqlite

_HOLIDAYS = {
    (1, 1): "元旦", (2, 14): "情人节", (5, 1): "劳动节", (6, 1): "儿童节", (10, 1): "国庆节",
    (10, 31): "万圣夜", (12, 24): "平安夜", (12, 25): "圣诞节", (12, 31): "今年的最后一天",
}
# Lunar dates, written out so no calendar library is needed. A year past the end only loses these.
_SPRING_FESTIVAL = (
    date(2027, 2, 6), date(2028, 1, 26), date(2029, 2, 13), date(2030, 2, 3), date(2031, 1, 23), date(2032, 2, 11),
)
_MID_AUTUMN = (
    date(2027, 9, 15), date(2028, 10, 3), date(2029, 9, 22), date(2030, 9, 12), date(2031, 10, 1), date(2032, 9, 19),
)
_LUNAR = {
    **{day: "春节" for day in _SPRING_FESTIVAL},
    **{day - timedelta(days=1): "除夕" for day in _SPRING_FESTIVAL},
    **{day: "中秋节" for day in _MID_AUTUMN},
}
# How a holiday is said when it is a plan's day; the first one found counts.
_CALLED = {
    "跨年": (12, 31), "元旦": (1, 1), "情人节": (2, 14), "劳动节": (5, 1), "五一": (5, 1), "儿童节": (6, 1), "国庆": (10, 1),
    "十一假期": (10, 1), "万圣": (10, 31), "平安夜": (12, 24), "圣诞": (12, 25), "除夕": "除夕", "年三十": "除夕", "春节": "春节",
    "过年": "春节", "中秋": "中秋节",
}
_KEPT_DAYS = ("生日", "纪念日")
NUMBER = r"\d{1,2}|[一二三四五六七八九十]{1,3}"
_RE_MONTH_DAY = re.compile(rf"(?<!\d)({NUMBER})\s*(?:月\s*({NUMBER})(?!\d)|[-/.]\s*(\d{{1,2}})(?![\d月/.-]))")
_RE_STORE_KEY = re.compile(r"[A-Za-z]+(?:_|$)")
_DIGITS = {digit: value for value, digit in enumerate("一二三四五六七八九", 1)}
# After this many of the player's messages in a day the character has had its chance to bring it up.
_FIRST_MESSAGES = 3


def day_number(text: str) -> int:
    """12, 十二 or 二十八 as a number."""
    if text.isdigit():
        return int(text)
    tens, ten, ones = text.rpartition("十")
    return (_DIGITS.get(tens, 1) * 10 if ten else 0) + _DIGITS.get(ones, 0)


def fact_text(key: str, value: str) -> str:
    """A noted fact in the player's words; a key such as ``note_生日`` is the store's own and stays out."""
    told = value if _RE_STORE_KEY.match(key) else f"{key}：{value}"
    return " ".join(told.split()).replace("【", "「").replace("】", "」")[:80]


def month_days(text: str) -> list[tuple[int, int]]:
    """Every (month, day) written in ``text``, such as 3月5号, 三月五日 or 3/5; not checked against a calendar."""
    return [(day_number(month), day_number(day or marked)) for month, day, marked in _RE_MONTH_DAY.findall(text)]


def holiday_after(text: str, start: date) -> date | None:
    """The next day of the holiday named in ``text``; None when it names none, or one that has only just passed."""
    called = next((day for name, day in _CALLED.items() if name in text), None)
    if called is None:
        return None
    if isinstance(called, str):
        days = sorted(day for day, name in _LUNAR.items() if name == called)
    else:
        days = [date(start.year, *called), date(start.year + 1, *called)]
    coming = next((day for day in days if day >= start), None)
    return coming if coming and (coming - start).days < 300 else None


async def day_is_young(conn: aiosqlite.Connection, session_id: str, now: datetime) -> bool:
    """Whether these are still the player's first few messages of ``now``'s day in this chat."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    said_today = list(await conn.execute_fetchall(
        "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'user' AND created_at >= ?;",
        (session_id, midnight.strftime("%Y-%m-%d %H:%M:%S")),
    ))[0][0]
    return said_today <= _FIRST_MESSAGES


def _falls_on(text: str, today: date) -> bool:
    return (today.month, today.day) in month_days(text)


def special_days(today: date, facts: Iterable[tuple[str, str]] = ()) -> list[str]:
    """What today is: holidays first, then the noted days among ``facts`` (key, value) that fall on it."""
    found = [name for name in (_HOLIDAYS.get((today.month, today.day)), _LUNAR.get(today)) if name]
    for key, value in facts:
        fact = fact_text(key, value)
        if any(word in fact for word in _KEPT_DAYS) and "农历" not in fact and _falls_on(fact, today):
            found.append(f"玩家告诉过你的「{fact}」（没写是谁的，就是玩家的，不是你的）")
    return found


async def build_special_day_hint(
    conn: aiosqlite.Connection, session_id: str, user_id: str, character_id: int, utc_offset_minutes: int | None,
) -> str | None:
    """Only for the first few messages of the day, so the character does not keep congratulating."""
    if utc_offset_minutes is None:
        return None
    now = datetime.now(timezone(timedelta(minutes=utc_offset_minutes)))
    facts = await conn.execute_fetchall(
        "SELECT fact_key, fact_value FROM user_memories WHERE user_id = ? AND (character_id = ? OR character_id IS NULL)"
        " AND (fact_key || fact_value LIKE '%生日%' OR fact_key || fact_value LIKE '%纪念日%') ORDER BY id LIMIT 20;",
        (user_id, character_id),
    )
    days = special_days(now.date(), [(str(row[0]), str(row[1])) for row in facts])
    if not days or not await day_is_young(conn, session_id, now):
        return None
    return (
        f"【今天是特别的日子】今天是{'，也是'.join(days)}。今天还没提过的话，找个合适的时机按你的性格自然地提一次，"
        "是谁的日子不要弄错；已经提过就不要再提，剧情里正发生要紧的事时可以不提。"
    )
