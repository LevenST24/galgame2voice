"""Reminds the character of a plan the player told them about, on its day and when they next talk after it."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

import aiosqlite

from galgame2voice.services.chat_pipelines.special_day import day_is_young, month_days
from galgame2voice.services.chat_pipelines.story_clock import parse_said_at

_WEEKDAYS = {name: index for index, name in enumerate("一二三四五六日")} | {"天": 6, "末": 5}
_RE_WEEKDAY = re.compile(r"(?<![一二两三四五六七八九十几\d])(下{0,2})个?(?:周|星期|礼拜)([一二三四五六日天末])(?!次)")
_DAYS_AHEAD = (("大后天", 3), ("后天", 2), ("明天", 1), ("明晚", 1), ("明早", 1), ("明日", 1))
# A habit or a day kept every year is no plan, and what is over was never one.
_NO_PLAN = ("每", "生日", "纪念日", "昨天", "前天", "上周", "上星期", "上礼拜", "上个", "农历", "取消", "不去了")
_LONGEST_AGO = 14
_AGO = {0: "今天", 1: "昨天", 2: "前天"}
_RE_RELATIVE_DAY = re.compile(rf"大?后天|明[天日]|明(?=[早晚])|[这本]?个?{_RE_WEEKDAY.pattern}")


def plan_date(text: str, said_on: date) -> date | None:
    """The day a plan told on ``said_on`` is for, or None when it names no single day."""
    if any(word in text for word in _NO_PLAN):
        return None
    for word, days in _DAYS_AHEAD:
        if word in text:
            return said_on + timedelta(days=days)
    for month, day in month_days(text):
        for year in (said_on.year, said_on.year + 1):
            try:
                found = date(year, month, day)
            except ValueError:
                continue
            if found >= said_on:
                # A date most of a year ahead was one that had just passed.
                return found if (found - said_on).days < 300 else None
    weekday = _RE_WEEKDAY.search(text)
    if weekday is None:
        return None
    weeks, name = len(weekday[1]), _WEEKDAYS[weekday[2]]
    if weeks:
        return said_on + timedelta(days=7 * weeks + name - said_on.weekday())
    return said_on + timedelta(days=(name - said_on.weekday()) % 7)


def _retell(fact: str, ago: int) -> str:
    """The plan as it stands ``ago`` days after its day: 「明天」 read again later would be taken for tomorrow."""
    when = _AGO.get(ago, f"{ago}天前")
    told, changed = _RE_RELATIVE_DAY.subn(when, fact, count=1)
    return f"「{told}」{'' if changed else f'，就是{when}'}{'，已经过去了' if ago else ''}"


async def build_due_plan_hint(
    conn: aiosqlite.Connection, session_id: str, user_id: str, character_id: int, utc_offset_minutes: int | None,
) -> str | None:
    """On the plan's day, or the first day the two talk after it; only in that day's first few messages."""
    if utc_offset_minutes is None:
        return None
    zone = timezone(timedelta(minutes=utc_offset_minutes))
    now = datetime.now(zone)
    rows = await conn.execute_fetchall(
        "SELECT fact_key, fact_value, updated_at FROM user_memories WHERE user_id = ? AND character_id = ?"
        " AND category IN ('fact', 'promise', 'plan', 'appointment', 'todo') AND fulfilled_at IS NULL"
        " AND updated_at >= datetime('now', '-60 days') ORDER BY updated_at DESC LIMIT 60;",
        (user_id, character_id),
    )
    due: list[tuple[int, str]] = []
    for key, value, saved_at in rows:
        said_at = parse_said_at(saved_at)
        fact = " ".join(f"{key}：{value}".split()).replace("【", "「").replace("】", "」")[:80]
        said_on = said_at.astimezone(zone).date() if said_at else now.date()
        day = plan_date(fact, said_on)
        # What was said today is still fresh in the chat itself.
        if day and said_on < now.date() and 0 <= (now.date() - day).days <= _LONGEST_AGO:
            due.append(((now.date() - day).days, fact))
    if not due or not await day_is_young(conn, session_id, now):
        return None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    last = list(await conn.execute_fetchall(
        "SELECT MAX(m.created_at) FROM messages m JOIN sessions s ON s.id = m.session_id"
        " WHERE s.voice_profile_id = ? AND m.role = 'user' AND m.created_at < ?;",
        (character_id, midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
    ))[0][0]
    last_at = parse_said_at(last) if last else None
    quiet_days = (now.date() - last_at.astimezone(zone).date()).days if last_at else _LONGEST_AGO + 1
    told = [_retell(fact, ago) for ago, fact in sorted(due) if ago == 0 or quiet_days >= ago][:2]
    if not told:
        return None
    return (
        f"【玩家说过的安排】{'；'.join(told)}。还没提过的话，找个合适的时机按你的性格自然地问一句或说一句，"
        "不知道结果就不要替玩家下结论；已经聊过就不要再提，剧情里正发生要紧的事时可以不提。"
    )
