"""The character knows what time it is for the player and how long they have been away."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines import story_clock
from galgame2voice.services.chat_pipelines.story_clock import build_story_clock_hint, format_story_clock
from galgame2voice.services.chat_service import ChatService

CHINA = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 22, 22, 15, tzinfo=CHINA)


@pytest.mark.parametrize(("hour", "part"), [
    (0, "深夜0点多"), (4, "深夜4点多"), (5, "清晨5点多"), (9, "上午9点多"), (12, "中午12点多"),
    (13, "下午13点多"), (17, "傍晚17点多"), (19, "晚上19点多"), (23, "深夜23点多"),
])
def test_each_hour_has_its_part_of_the_day(hour, part):
    assert f"12月22日，星期二，{part}。" in format_story_clock(NOW.replace(hour=hour))


@pytest.mark.parametrize(("ago", "said"), [
    (timedelta(minutes=20), None), (timedelta(hours=3, minutes=59), None), (timedelta(hours=6), "6个小时前"),
    (timedelta(hours=23), "昨天"), (timedelta(days=2), "前天"), (timedelta(days=9), "9天前"),
])
def test_a_long_break_is_mentioned_and_a_short_one_is_not(ago, said):
    hint = format_story_clock(NOW, (NOW - ago).astimezone(timezone.utc))
    assert ("上一次说话" in hint) is (said is not None)
    assert said is None or f"上一次说话是{said}" in hint


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


async def _hint(db_path, monkeypatch, *, settings="{}", offset=480):
    monkeypatch.setattr(story_clock, "datetime", _Clock)
    async with get_db(db_path) as conn:
        await conn.execute("INSERT OR IGNORE INTO sessions(id, title) VALUES('s', 't')")
        await conn.execute(
            "INSERT INTO messages(session_id, role, content_chinese, created_at) VALUES('s','assistant','晚安','2026-12-19 15:00:00')")
        await conn.execute(
            "INSERT INTO messages(session_id, role, content_chinese, created_at) VALUES('s','user','在吗','2026-12-22 14:15:00')")
        return await build_story_clock_hint(conn, "s", SimpleNamespace(settings_json=settings), "在吗", offset)


async def test_the_break_counts_from_before_the_question_in_the_players_own_zone(temp_db_path, monkeypatch):
    hint = await _hint(temp_db_path, monkeypatch)
    assert "晚上22点多" in hint and "3天前" in hint


async def test_another_time_zone_moves_the_clock(temp_db_path, monkeypatch):
    assert "清晨6点多" in await _hint(temp_db_path, monkeypatch, offset=-480)


async def test_a_background_fixed_to_night_wins_over_the_clock(temp_db_path, monkeypatch):
    hint = await _hint(temp_db_path, monkeypatch, settings='{"advBgTime": "evening"}')
    assert "画面里是傍晚" in hint and "22点" not in hint and "3天前" in hint
    assert "22点多" in await _hint(temp_db_path, monkeypatch, settings='{"advBgTime": "auto"}')


async def test_the_model_is_told_the_time(temp_db_path):
    service = ChatService(db_path=temp_db_path)
    async with get_db(temp_db_path) as conn:
        session = await crud.get_session(conn, "default")
        messages = await service._prepare_messages(conn, "default", "你好", session=session, utc_offset_minutes=480)
    assert messages[0].content.count("【现在的时间】") == 1
    assert await build_story_clock_hint(None, "default", session, "你好", None) is None
