"""A pose the model never changes still changes, and slightly wrong expressions are saved."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.services.chat_pipelines.acting_sanitizer import sanitize_act
from galgame2voice.services.chat_pipelines.pose_changes import cue_motion, due_pose, pose_rest
from galgame2voice.services.chat_pipelines.stream_workers import publish_line

MENU = {
    "poses": ["a", "a2", "b", "bh"],
    "pose_names": {"a": "手抵下巴", "a2": "双手抱臂", "b": "手抚胸口", "bh": "手抚胸口·睡乱发"},
    "faces": ["微笑"],
    "look_faces": {"a": ["微笑", "生气"], "a2": ["微笑", "生气"], "b": ["微笑", "惊讶轻语"], "bh": ["微笑"]},
    "default_pose": "a",
}


def _turn(*lines):
    return ChatMessage(role="assistant", content=json.dumps(
        {"lines": [{"zh": "嗯", "emotion": emotion, "act": {"pose": pose} if pose else {}} for pose, emotion in lines]}
    ))


def _due(turns, last, emotion, current="a", face=None):
    return due_pose({**MENU, "pose_rest": {"turns": turns, "emotion": last}}, current, emotion=emotion, face=face)


def test_rest_counts_turns_since_the_pose_changed():
    user = ChatMessage(role="user", content="嗯")
    assert pose_rest([]) == {"turns": 0, "emotion": None}
    assert pose_rest([user, _turn((None, "happy")), user, _turn((None, "sad"))]) == {"turns": 2, "emotion": "sad"}
    assert pose_rest([_turn(("b", "shy")), _turn(("a", "shy")), _turn((None, "cool"))]) == {"turns": 2, "emotion": "cool"}
    assert pose_rest([_turn(("a", "shy"), ("b", "happy"))]) == {"turns": 0, "emotion": "happy"}
    assert pose_rest([ChatMessage(role="assistant", content="旧格式")]) == {"turns": 0, "emotion": None}


def test_pose_changes_with_the_emotion_or_after_a_while():
    assert _due(0, None, "angry") is None  # A new chat starts in its own pose.
    assert _due(1, "happy", "happy") is None
    assert _due(1, "happy", "angry") is None  # Changing on every reply looks like hopping.
    assert _due(2, "happy", "happy") is None
    assert _due(2, "happy", "angry") == "a2"
    assert _due(2, "happy", "shy") == "b"
    assert _due(3, "happy", "happy") == "a2"
    assert _due(2, "happy", "angry", face="惊讶轻语") == "b"  # Never at the cost of the expression.
    assert _due(2, "happy", "shy", current="b") != "bh"  # Loose hair must not come and go.
    assert due_pose(None, None, emotion="shy", face=None) is None
    assert due_pose(MENU, "a", emotion="shy", face=None) is None


@pytest.mark.parametrize("act,expected", [
    ({"face": "a2"}, {"pose": "a2"}),
    ({"face": "a2", "pose": "b"}, {"pose": "b"}),
    ({"face": "惊讶轻语"}, {"face": "惊讶轻语", "pose": "b"}),
    ({"face": "惊讶轻语", "pose": "a"}, {"pose": "a"}),
    ({"face": "惊讶", "pose": "b"}, {"face": "惊讶轻语", "pose": "b"}),
    ({"face": "温柔微笑"}, {"face": "微笑"}),
    ({"face": "笑"}, {"face": "微笑"}),
    ({"face": "大哭"}, {}),
])
def test_slightly_wrong_faces_are_saved(act, expected):
    assert sanitize_act(act, MENU, line_index=0, character="测试", current_pose="a") == expected


async def _staged(lines, rest, field="pose"):
    run = SimpleNamespace(
        current_pose=None, current_scene=None, move_added=False, pose_changes=0, pose_left=None, motion_used=False,
        lines=[], event_queue=None, cancel_event=None, shutdown_event=None,
        parser=SimpleNamespace(reply_generation=0, line_scanner=SimpleNamespace(format="lines")),
    )
    coordinator = SimpleNamespace(
        acting_menu={**MENU, "pose_rest": rest}, character_name="测试", _put_with_cancel=AsyncMock(return_value=True)
    )
    for index, (emotion, act) in enumerate((emotion, dict(act)) for emotion, act in lines):
        await publish_line(coordinator, run, {"index": index, "zh": act.pop("zh", "那个"), "emotion": emotion, "act": act})
    return [line["act"].get(field) for line in run.lines]


async def test_a_reply_changes_pose_once_and_the_models_choice_wins():
    rest = {"turns": 2, "emotion": "happy"}
    assert await _staged([("happy", {}), ("angry", {}), ("shy", {})], rest) == [None, "a2", None]
    assert await _staged([("happy", {"pose": "b"}), ("angry", {})], rest) == ["b", None]
    # A model that repeats the current pose on every line is standing still too.
    assert await _staged([("shy", {"pose": "a"})], rest) == ["b"]
    assert await _staged([("shy", {})], {"turns": 0, "emotion": None}) == [None]
    # The model does not twitch back to the pose just left, nor change without end.
    assert await _staged([("shy", {}), ("shy", {"pose": "a"})], rest) == ["b", None]
    assert await _staged([("shy", {"pose": p}) for p in ("b", "a2", "a")], rest) == ["b", "a2", None]
    # Unless the expression it wants is only drawn in that pose.
    assert await _staged([("shy", {}), ("shy", {"pose": "a", "face": "生气"})], rest) == ["b", "a"]


@pytest.mark.parametrize("zh,emotion,motion", [
    ("嗯，我知道了。", "gentle", "nod"), ("诶？真的吗？", "happy", "startle"), ("唉，又来了。", "sad", "sigh"),
    ("不行，绝对不行。", "angry", "head-shake"), ("不要忘了带伞。", "gentle", None), ("最喜欢你了！", "happy", "bounce"),
    ("那个……其实……", "shy", "fidget"), ("今天天气不错。", "gentle", None),
])
def test_words_ask_for_a_small_motion(zh, emotion, motion):
    assert cue_motion(zh, emotion) == motion


async def test_one_motion_per_reply():
    rest = {"turns": 0, "emotion": None}
    assert await _staged([("happy", {"zh": "嗯，好。"}), ("happy", {"zh": "太好了！"})], rest, "motion") == ["nod", None]
    assert await _staged([("happy", {"motion": "lean-in"}), ("happy", {"zh": "太好了！"})], rest, "motion") == ["lean-in", None]
