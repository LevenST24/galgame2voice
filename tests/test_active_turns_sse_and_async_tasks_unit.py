"""Unit tests for active_turns, async_tasks, sse, stage_direction_emotion, japanese_marks, japanese_numbers, and windows_runtime."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from types import SimpleNamespace

import pytest

from galgame2voice.utils import windows_runtime
from galgame2voice.utils.active_turns import begin_turn, end_turn, stop_active_turns
from galgame2voice.utils.async_tasks import (
    await_protected,
    cancel_and_drain,
    drain_background_tasks,
    gather_owned,
)
from galgame2voice.utils.japanese_marks import (
    drop_quote_marks,
    read_middle_dots,
    read_wave_dash,
)
from galgame2voice.utils.japanese_numbers import spell_out_japanese_numbers
from galgame2voice.utils.sse import format_sse_frame
from galgame2voice.utils.stage_direction_emotion import (
    has_affirmed_keyword,
    infer_stage_cue_emotion,
    is_negated_tag,
)


# ---------------------------------------------------------------------------
# active_turns.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_turns_begin_end_and_stop() -> None:
    cancel_ev = asyncio.Event()
    token = begin_turn(cancel_ev)

    result_holder: list[bool] = []

    def stopper() -> None:
        result_holder.append(stop_active_turns(timeout=1.0))

    thread = threading.Thread(target=stopper)
    thread.start()
    await asyncio.wait_for(cancel_ev.wait(), timeout=1.0)
    end_turn(token)
    thread.join(timeout=1.0)
    assert result_holder == [True]


# ---------------------------------------------------------------------------
# async_tasks.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_tasks_helpers() -> None:
    async def work(val: int) -> int:
        await asyncio.sleep(0.01)
        return val

    assert await await_protected(work(7)) == 7

    t1 = asyncio.create_task(work(1))
    t2 = asyncio.create_task(work(2))
    assert await gather_owned([t1, t2]) == [1, 2]

    slow = asyncio.create_task(asyncio.sleep(10))
    await cancel_and_drain([slow])
    assert slow.cancelled() or slow.done()

    straggler = asyncio.create_task(asyncio.sleep(10))
    await drain_background_tasks([straggler], timeout=0.01)
    assert straggler.done()


# ---------------------------------------------------------------------------
# sse.py
# ---------------------------------------------------------------------------


def test_format_sse_frame() -> None:
    assert format_sse_frame("raw\n\n") == "raw\n\n"
    assert format_sse_frame({"event": ":keep-alive"}) == ": keep-alive\n\n"
    assert format_sse_frame({"comment": ": ping\n\n"}) == ": ping\n\n"

    frame = format_sse_frame({"event": "chunk", "data": {"text": "hello"}})
    assert frame.startswith("event: chunk\ndata: ")
    assert frame.endswith("\n\n")
    payload = json.loads(frame.split("data: ", 1)[1].strip())
    assert payload == {"text": "hello"}


# ---------------------------------------------------------------------------
# stage_direction_emotion.py
# ---------------------------------------------------------------------------


def test_stage_direction_emotion_helpers() -> None:
    assert has_affirmed_keyword("我很开心", "开心") is True
    assert has_affirmed_keyword("我不开心", "开心") is False
    assert is_negated_tag("（不开心）", "开心") is True
    assert is_negated_tag("(not happy)", "happy") is True
    assert is_negated_tag("(happy)", "happy") is False

    bracket_re = re.compile(r"[（(]([^）)]+)[）)]|\*([^*]+)\*|\[([^\]]+)\]")
    strip_edges_re = re.compile(r"^[\s~〜!！?？…]+|[\s~〜!！?？…]+$")
    punct_strip_re = re.compile(r"[。、！!？?…\s]+")
    assert infer_stage_cue_emotion("（开心）你好", bracket_re, strip_edges_re, punct_strip_re) == "happy"
    assert infer_stage_cue_emotion("（不开心）你好", bracket_re, strip_edges_re, punct_strip_re) is None


# ---------------------------------------------------------------------------
# japanese_marks.py
# ---------------------------------------------------------------------------


def test_japanese_marks() -> None:
    assert read_wave_dash("おはよ〜") == "おはよー"
    assert read_wave_dash("好き〜嫌い") == "好きー嫌い"
    assert drop_quote_marks("「おはよう」って言ったでしょ！") == "おはようって言ったでしょ！"
    assert drop_quote_marks("It’s fine") == "It's fine"
    assert read_middle_dots("えっと・・・") == "えっと…"
    assert read_middle_dots("アリス・マーガトロイド") == "アリス、マーガトロイド"


# ---------------------------------------------------------------------------
# japanese_numbers.py
# ---------------------------------------------------------------------------


def test_spell_out_japanese_numbers() -> None:
    # No kana -> only fullwidth digits & thousands comma normalized
    assert spell_out_japanese_numbers("1,000元") == "1000元"
    assert spell_out_japanese_numbers("1,000円です") == "1000円です"
    assert spell_out_japanese_numbers("10:30に集合") == "10時30分に集合"
    assert spell_out_japanese_numbers("1.5倍だよ") == "1点5倍だよ"
    assert spell_out_japanese_numbers("50%オフ") == "50パーセントオフ"
    assert spell_out_japanese_numbers("-5℃です") == "マイナス5度です"
    assert spell_out_japanese_numbers("3〜5人です") == "3から5人です"


# ---------------------------------------------------------------------------
# windows_runtime.py
# ---------------------------------------------------------------------------


def test_disable_console_quick_edit_cross_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_runtime.sys, "platform", "linux")
    windows_runtime.disable_console_quick_edit()

    calls: list[tuple[int, int]] = []
    fake_api = SimpleNamespace(
        GetStdHandle=lambda _n: 123,
        GetConsoleMode=lambda _h, mode_ptr: True,
        SetConsoleMode=lambda h, mode: calls.append((h, mode)) or True,
    )
    monkeypatch.setattr(windows_runtime.sys, "platform", "win32")
    monkeypatch.setattr(windows_runtime, "kernel32", lambda: fake_api)
    windows_runtime.disable_console_quick_edit()
    assert len(calls) == 1
    assert calls[0][0] == 123
    assert calls[0][1] & 0x0080
