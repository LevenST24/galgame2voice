"""The background follows a place the player proposes, even when the model writes no scene."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.services.chat_pipelines.scene_moves import find_move_proposal, format_move_hint, reads_as
from galgame2voice.services.chat_pipelines.stream_workers import publish_line

MENU = {
    "scenes": ["cafe/amusement_park"],
    "scene_names": {
        "cafe/amusement_park": "游乐园", "cafe/front": "咖啡店门前", "cafe/hall": "咖啡店内", "cafe/station": "车站前",
        "cafe/shrine": "神社", "cafe/approach": "神社参道", "cafe/campus": "大学校园", "cafe/room": "主角房间",
    },
    "other_scenes": {"sea/seaside": "海边", "sea/park": "公园"},
}


def _target(text, history=(), current="cafe/hall"):
    proposal = find_move_proposal(text, history, MENU, current=current)
    return proposal and (proposal.get("scene") or proposal["place"])


@pytest.mark.parametrize("text,target", [
    ("我们去游乐园吧", "cafe/amusement_park"),
    ("我们去游乐园好不好？", "cafe/amusement_park"),
    ("要不要一起去公园？", "sea/park"),
    ("我们去海边走走", "sea/seaside"),
    ("去神社参道看看吧", "cafe/approach"),
    ("走吧，去车站", "cafe/station"),
    ("游乐园到了！", "cafe/amusement_park"),
    ("我们去水族馆吧", "水族馆"),
])
def test_a_proposal_names_the_place(text, target):
    assert _target(text) == target


@pytest.mark.parametrize("text", [
    "你上次去游乐园是什么时候？", "今天天气真好", "你喜欢海吗？", "下周末想去游乐园，你觉得呢？", "我们聊聊游乐园吧",
    "不想去游乐园", "你一个人去商场吧", "他们去游乐园吧", "我们别去游乐园了", "今天我和朋友去了游乐园", "我们去吃饭吧", "去那边看看吧", "我去学校了，咱们晚点聊", "好啊",
])
def test_only_talking_about_a_place_is_no_proposal(text):
    assert _target(text) is None


def test_going_back_and_staying():
    assert _target("走，回店里去", current="cafe/amusement_park") == "cafe/hall"
    assert _target("我们去游乐园吧", current="cafe/amusement_park") is None
    assert find_move_proposal("我们去游乐园吧", [], {"scenes": []}, current=None) is None
    assert find_move_proposal("我们去游乐园吧", [], None, current=None) is None


def test_agreeing_to_the_last_exchange_keeps_its_place():
    asked = [ChatMessage(role="user", content="我们去游乐园吧"),
             ChatMessage(role="assistant", content=json.dumps({"lines": [{"zh": "诶？现在吗？"}]}))]
    assert _target("好啊，现在就出发", asked) == "cafe/amusement_park"
    offered = [ChatMessage(role="user", content="好无聊"),
               ChatMessage(role="assistant", content=json.dumps({"lines": [{"zh": "要不要一起去海边？"}]}))]
    assert _target("好啊", offered) == "sea/seaside"
    assert _target("不了，好累", offered) is None
    assert _target("好啊，明天吧", offered) is None


@pytest.mark.parametrize("zh,expected", [
    ("好啊，我们走吧！", "go"),
    ("好呀！", "go"),
    ("真拿你没办法，陪你去就是了。", "go"),
    ("没办法，就陪陪你吧。", "go"),
    ("哇，太棒了，我最喜欢游乐园了！", "go"),
    ("准备好了吗？出发！", "go"),
    ("我们到游乐园啦！", "go"),
    # Both were missed in a run with a real model: 「不」 and 「？」 do not always refuse.
    ("好的！那我陪你去吧～不过我是死神哦，所以不能一直陪着你～", "go"),
    ("我可是超级吃货呢！怎么能不去呢～", "go"),
    ("好呀，不过今天不行。", "stay"),
    ("不要，太幼稚了。", "stay"),
    ("下次一起去吧。", "stay"),
    ("没办法，店里走不开。", "stay"),
    ("太好了，不过得等我下班。", "stay"),
    ("可以啊，但是今天客人很多。", "stay"),
    ("我最喜欢待在店里了。", "stay"),
    ("对呀，我们可以看到很多有趣的鱼哦！", "go"),
    ("诶，真的要去吗？", None),
    ("要不要一起去散个步？听说那里的风特别清爽呢～", None),
    ("好无聊的提议。", None),
    ("给玩家看的中文台词", None),
])
def test_the_characters_words_decide(zh, expected):
    assert reads_as({"scene": "x", "name": "游乐园"}, zh) == expected


def test_hint_shows_the_exact_field():
    assert '"scene": "cafe/amusement_park"' in format_move_hint({"scene": "cafe/amusement_park", "name": "游乐园"})
    assert '"scene": "水族馆"' in format_move_hint({"place": "水族馆", "name": "水族馆"})


async def _acts(lines, proposal={"scene": "cafe/amusement_park", "name": "游乐园", "certain": False}):  # noqa: B006
    run = SimpleNamespace(
        current_pose=None, current_scene=None, move_added=False, pose_changes=0, pose_left=None, motion_used=True, lines=[],
        event_queue=None, cancel_event=None, shutdown_event=None,
        parser=SimpleNamespace(reply_generation=0, line_scanner=SimpleNamespace(format="lines")),
    )
    menu = {**MENU, "scenes": list(MENU["scene_names"]), "move_proposal": proposal, "current_scene": "cafe/hall"}
    coordinator = SimpleNamespace(acting_menu=menu, character_name="夏目", _put_with_cancel=AsyncMock(return_value=True))
    for index, (zh, act) in enumerate(lines):
        await publish_line(coordinator, run, {"index": index, "zh": zh, "act": dict(act)})
    return [line["act"] for line in run.lines]


async def test_stage_moves_once_when_the_model_writes_no_scene():
    park = {"scene": "cafe/amusement_park"}
    home = {"scene": "cafe/hall"}
    assert await _acts([("诶？", {}), ("我们走吧！", {}), ("到了，人好多。", {})]) == [{}, park, {}]
    # A change of mind goes back.
    assert await _acts([("好啊。", {}), ("不过今天太晚了。", {}), ("嗯。", {})]) == [park, home, {}]
    assert await _acts([("才不去呢。", {}), ("你自己玩。", {})]) == [{}, {}]
    # Writing the place they are still in is no move.
    assert await _acts([("走吧！", {"scene": "cafe/hall"})]) == [park]


async def test_the_models_own_scene_wins():
    assert await _acts([("走吧，先去神社。", {"scene": "cafe/shrine"}), ("到了。", {})]) == [{"scene": "cafe/shrine"}, {}]
    assert await _acts([("走吧！", {})], {"place": "水族馆", "name": "水族馆", "certain": False}) == [{"place": "水族馆"}]
