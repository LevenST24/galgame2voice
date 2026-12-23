"""Tells the character what time it is for the player, and how long ago the two last spoke."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite

_DAY_PARTS = ((5, "深夜"), (8, "清晨"), (11, "上午"), (13, "中午"), (17, "下午"), (19, "傍晚"), (23, "晚上"), (24, "深夜"))
_PINNED_PARTS = {"day": "白天", "evening": "傍晚", "night": "夜晚"}
_WEEKDAYS = "一二三四五六日"
_SHORT_BREAK = timedelta(hours=4)


def _pinned_part(session: Any | None) -> str | None:
    """The time of day the player fixed for the background, or None when it follows the clock."""
    try:
        settings = json.loads(getattr(session, "settings_json", None) or "{}")
    except (TypeError, ValueError):
        return None
    chosen = settings.get("advBgTime") if isinstance(settings, dict) else None
    return _PINNED_PARTS.get(chosen) if isinstance(chosen, str) else None


def describe_break(last: datetime, now: datetime) -> str:
    """How long ago ``last`` was, in words; empty for a break too short to mention."""
    last = last.astimezone(now.tzinfo)
    days = (now.date() - last.date()).days
    if now - last < _SHORT_BREAK:
        return ""
    if days <= 0:
        return f"{int((now - last).total_seconds() // 3600)}个小时前"
    return {1: "昨天", 2: "前天"}.get(days, f"{days}天前")


def format_story_clock(now: datetime, last_said_at: datetime | None = None, pinned_part: str | None = None) -> str:
    """The prompt hint for ``now`` in the player's own time zone."""
    if pinned_part:
        moment = f"画面里是{pinned_part}。"
    else:
        part = next(name for end, name in _DAY_PARTS if now.hour < end)
        moment = f"{now.month}月{now.day}日，星期{_WEEKDAYS[now.weekday()]}，{part}{now.hour}点多。"
    ago = describe_break(last_said_at, now) if last_said_at else ""
    since = f"你们上一次说话是{ago}，这是玩家隔了一阵再来找你。" if ago else ""
    return (
        f"【现在的时间】{moment}{since}"
        "问候和提到时间的话要对得上，不用特意报时；剧情里说好了别的时间时，以剧情为准。"
    )


def parse_said_at(stored: Any) -> datetime | None:
    """A message's saved time; the database keeps UTC without saying so."""
    try:
        said = datetime.fromisoformat(str(stored).replace("Z", "+00:00"))
    except ValueError:
        return None
    return said if said.tzinfo else said.replace(tzinfo=timezone.utc)


async def _last_said_at(conn: aiosqlite.Connection, session_id: str, user_prompt: str) -> datetime | None:
    async with conn.execute(
        "SELECT role, content_chinese, created_at FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 2",
        (session_id,),
    ) as cursor:
        rows = list(await cursor.fetchall())
    # The question being answered is usually saved already; it is not the previous time they spoke.
    if rows and rows[0][0] == "user" and rows[0][1] == user_prompt:
        rows.pop(0)
    return parse_said_at(rows[0][2]) if rows else None


async def is_back_after_break(conn: aiosqlite.Connection, session_id: str, user_prompt: str) -> bool:
    """Whether the player speaks now for the first time in hours."""
    return is_hours_ago(await _last_said_at(conn, session_id, user_prompt))


def is_hours_ago(last: datetime | None) -> bool:
    """Whether ``last`` lies a break behind now that is worth mentioning."""
    return last is not None and datetime.now(timezone.utc) - last >= _SHORT_BREAK


async def build_story_clock_hint(
    conn: aiosqlite.Connection, session_id: str, session: Any | None, user_prompt: str,
    utc_offset_minutes: int | None,
) -> str | None:
    """``utc_offset_minutes`` comes from the player's browser; this machine may be in another zone (Docker)."""
    if utc_offset_minutes is None:
        return None
    return format_story_clock(
        datetime.now(timezone(timedelta(minutes=utc_offset_minutes))),
        await _last_said_at(conn, session_id, user_prompt),
        _pinned_part(session),
    )
