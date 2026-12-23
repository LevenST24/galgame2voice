"""A phrase the character keeps using is left out of the history that would make it use it again."""

import json

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.reply_variety import without_repeats
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.session_manager import SessionManager


def _reply(*lines: tuple[str, str]) -> ChatMessage:
    return ChatMessage(role="assistant", content=json.dumps(
        {"lines": [{"zh": zh, "ja": ja, "emotion": "gentle", "act": {}} for zh, ja in lines]}, ensure_ascii=False))


def _said(messages: list[ChatMessage], lang: str = "zh") -> list[list[str]]:
    return [[line[lang] for line in json.loads(m.content)["lines"]] for m in messages]


def test_an_opening_used_three_times_is_left_out_everywhere():
    history = [_reply(("呵呵，你来啦。", "ふふ、来たのね。")), _reply(("呵呵……真的吗？", "ふふ……本当？")),
               _reply(("好呀，走吧。", "いいよ、行こう。")), _reply(("呵呵！太好了，呵呵。", "ふふっ、よかった。"))]
    result = without_repeats(history)
    assert _said(result) == [["你来啦。"], ["真的吗？"], ["好呀，走吧。"], ["太好了，呵呵。"]]
    assert _said(result, "ja") == _said(history, "ja"), "the Japanese opening was only used twice"
    assert json.loads(result[0].content)["lines"][0]["emotion"] == "gentle"
    assert "呵呵" in history[0].content, "the caller's messages are not changed"


def test_varied_replies_stay_as_they_were():
    twice = [_reply(("呵呵，早。", "ふふ、おはよう。")), _reply(("呵呵，好。", "ふふ、いいよ。"))]
    assert without_repeats(twice) == twice
    # Nothing would be left of these, and a whole clause is not a tic.
    for lines in ([("呵呵。", "ふふ。")], [("今天我们去新开的店，好吗", "今日は新しいお店に行こう、いい？"), ("好呀。", "うん。")]):
        same = [_reply(*lines), ChatMessage(role="user", content="呵呵，嗯")] * 2 + [_reply(lines[0])]
        assert [m.content for m in without_repeats(same)][1] == "呵呵，嗯"
        assert all(m.content for m in without_repeats(same))
    only = [_reply(("呵呵。", "ふふ。"))] * 4
    assert without_repeats(only) == only


def test_a_line_said_twice_stays_only_where_it_was_said_last():
    line = ("我会一直陪着你的。", "ずっとそばにいるよ。")
    history = [_reply(("早。", "おはよう。"), line), _reply(("嗯。", "うん。"), line), _reply(line)]
    assert _said(without_repeats(history)) == [["早。"], ["嗯。"], [line[0]]]


def test_nearly_the_same_line_in_three_replies_stays_only_where_it_was_said_last():
    ways = ["今天也辛苦了，要好好休息哦。", "今天也辛苦了，记得好好休息哦。", "今天也辛苦啦，要好好休息呀！"]
    history = [_reply((f"第{'一二三'[i]}件事。", "はい。"), (way, "おつかれさま。")) for i, way in enumerate(ways)]
    assert _said(without_repeats(history)) == [["第一件事。"], ["第二件事。"], ["第三件事。", ways[2]]]
    back = [*history, _reply(("嗯。", "うん。"), (ways[0], "おつかれさま。"))]
    assert _said(without_repeats(back))[2:] == [["第三件事。"], ["嗯。", ways[0]]], "the newest stays although it was said before"
    # Twice may be a changed plan, which has to stay as it was told.
    plans = [_reply(("明天早上八点见吧。", "八時ね。")), _reply(("明天早上九点见吧。", "九時ね。"))]
    assert without_repeats(plans) == plans


def test_old_replies_and_unreadable_ones_are_not_touched():
    old = [_reply(("呵呵，早。", "ふふ、おはよう。"))] * 3
    fresh = [_reply((f"第{i}件事说完了", f"{i}つ目の話はおしまい")) for i in range(5)]
    assert without_repeats([*old, *fresh]) == [*old, *fresh]
    broken = [ChatMessage(role="assistant", content=text) for text in ("呵呵", "[]", '{"lines": 3}', '{"lines": [1]}')]
    assert without_repeats(broken) == broken


async def test_the_model_is_sent_the_history_without_the_repeats(temp_db_path):
    sm = SessionManager(temp_db_path)
    for i in range(3):
        await sm.add_turn("default", "user", f"问{i}", "")
        await sm.add_turn("default", "assistant", f"呵呵，第{i}个回答", f"ふふ、{i}番目の答え")
    async with get_db(temp_db_path) as conn:
        messages = await ChatService(db_path=temp_db_path)._prepare_messages(conn, "default", "你好")
    assert _said([m for m in messages if m.role == "assistant"]) == [[f"第{i}个回答"] for i in range(3)]
