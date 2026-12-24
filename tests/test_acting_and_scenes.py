"""The faces, poses and places the model may act with, and how the stage follows its words and the player's."""

import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db
from galgame2voice.services.background_manifest import Background
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_pipelines.acting_menu import (
    FACE_LIMIT, build_acting_menu, get_recent_pose, other_work_scenes, pick_face_labels, sanitize_act,
)
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES, validate_line
from galgame2voice.services.chat_pipelines.pose_changes import cue_motion, due_pose, pose_rest
from galgame2voice.services.chat_pipelines.reply_contract import render_lines_contract
from galgame2voice.services.chat_pipelines.scene_moves import find_move_proposal, format_move_hint, reads_as
from galgame2voice.services.chat_pipelines.stream_workers import publish_line
from tests.companion_support import add_chat, add_voice, asked_model, write_pack


def _portrait(**outfits) -> dict:
    """An outfit is a dict of face id -> label; the ``blush_`` ids are the blushing variants."""
    faces = {face: label for outfit in outfits.values() for face, label in outfit.items()}
    return {
        "enabled": True, "version": 2, "default_costume": next(iter(outfits)), "costumes": [{"id": o} for o in outfits],
        "sprites": {o: {face: {"file": f"{face}.png"} for face in labels} for o, labels in outfits.items()},
        "faces": {face: {"label": label, "blush": f"blush_{face}" if f"blush_{face}" in faces else None}
                  for face, label in faces.items()},
    }


def test_the_menu_lists_the_faces_of_the_outfit_worn():
    uniform = {"smile": "微笑", "smile_alt": "微笑", "blush_smile": "脸红微笑", "angry": "生气", "plain": ""}
    portrait = _portrait(uniform=uniform, casual={"smile": "微笑", "home": "便服脸"})
    assert build_acting_menu(portrait) == {
        "outfit": "uniform", "faces": ["微笑", "生气"], "face_ids": {"微笑": ["smile", "smile_alt"], "生气": ["angry"]},
        "poses": [], "blush": True, "motions": list(MOTIONS), "moves": list(MOVES), "fx": list(FX),
    }
    casual = build_acting_menu(portrait, "casual")
    assert (casual["faces"], casual["face_ids"], casual["blush"]) == (
        ["微笑", "便服脸"], {"微笑": ["smile"], "便服脸": ["home"]}, False)
    assert build_acting_menu(portrait, "missing")["outfit"] == "uniform"
    portrait["default_costume"] = "gone"
    assert build_acting_menu(portrait)["outfit"] == "uniform"


def test_a_layered_portrait_offers_the_poses_of_the_outfit_and_the_faces_they_share():
    def look(body, **faces):
        return {"body": body, "faces": {face: {"layers": [face], "blush": blush} for face, blush in faces.items()}}

    looks = {"a/uniform": look("1", smile=None, angry=None), "b/uniform": look("2", smile="x", sad=None),
             "twin/uniform": look("1", smile=None, angry=None), "a/casual": look("3", home=None)}
    for pose in ("a", "twin"):
        looks[f"{pose}/uniform"]["faces"]["shut"] = {"layers": ["shut"], "frameOnly": True}
    portrait = {
        "version": 3, "outfits": {"casual": {}, "uniform": {}}, "default_costume": "uniform", "default_pose": "a",
        "poses": {pose: {"name": f"姿势{pose}"} for pose in ("twin", "a", "b")}, "looks": looks,
        "faces": {"smile": {"label": "微笑"}, "angry": {"label": "生气"}, "sad": {"label": ""}, "home": {"label": "平常"}},
    }
    menu = build_acting_menu(portrait)
    assert (menu["outfit"], menu["poses"], menu["default_pose"]) == ("uniform", ["a", "b"], "a"), "twin looks like a"
    assert menu["pose_names"] == {"a": "姿势a", "b": "姿势b"} and menu["faces"] == ["微笑"]
    assert menu["look_faces"] == {"a": ["微笑", "生气"], "b": ["微笑", "sad"]}
    assert menu["look_blush"] == {"a": False, "b": True} and "shut" not in menu["face_ids"], "a frame of a blink"
    casual = build_acting_menu(portrait, "casual")
    assert (casual["poses"], casual["face_ids"], casual["blush"]) == (["a"], {"平常": ["home"]}, False)
    assert build_acting_menu({**portrait, "default_pose": "b"})["default_pose"] == "b"
    assert build_acting_menu({**portrait, "default_costume": "gone"})["outfit"] == "casual"


def test_a_long_face_list_keeps_plain_expressions_first():
    many = {f"face-{i}": f"标签{i}" for i in range(FACE_LIMIT + 5)} | {"again": "标签0"}
    menu = build_acting_menu(_portrait(only=many))
    assert menu["faces"] == [f"标签{i}" for i in range(FACE_LIMIT)] and menu["face_ids"]["标签0"] == ["face-0", "again"]
    labels = ["微笑", "阴影·微笑", "泪眼·微笑", "闭眼微笑", "惊讶轻语", "生气", "无高光·生气", "害羞"]
    assert pick_face_labels(labels, 6) == ["微笑", "泪眼·微笑", "闭眼微笑", "惊讶轻语", "生气", "害羞"]


MENU = {
    "poses": ["a", "a2", "b", "bh"],
    "pose_names": {"a": "手抵下巴", "a2": "双手抱臂", "b": "手抚胸口", "bh": "手抚胸口·睡乱发"},
    "faces": ["微笑"], "blush": True, "motions": list(MOTIONS), "fx": list(FX), "default_pose": "a",
    "look_faces": {"a": ["微笑", "生气"], "a2": ["微笑", "生气"], "b": ["微笑", "惊讶轻语"], "bh": ["微笑"]},
}


@pytest.mark.parametrize(("act", "kept"), [
    ({"face": "微笑", "pose": "a", "motion": "nod", "blush": True, "fx": "heart"}, ...),
    ({"face": "不存在", "pose": "c", "motion": "laugh", "blush": "yes", "fx": "flash", "outfit": "casual"}, {}),
    # Slightly wrong expressions are saved.
    ({"face": "a2"}, {"pose": "a2"}), ({"face": "惊讶轻语"}, {"face": "惊讶轻语", "pose": "b"}),
    ({"face": "惊讶轻语", "pose": "a"}, {"pose": "a"}), ({"face": "惊讶", "pose": "b"}, {"face": "惊讶轻语", "pose": "b"}),
    ({"face": "温柔微笑"}, {"face": "微笑"}), ({"face": "笑"}, {"face": "微笑"}),
])
def test_only_what_the_menu_offers_is_acted(act, kept):
    assert sanitize_act(act, MENU, line_index=0, character="测试", current_pose="a") == (act if kept is ... else kept)


def test_without_a_portrait_only_motions_are_left():
    act = {"face": "微笑", "pose": "a", "motion": "nod", "blush": True, "fx": "heart"}
    assert sanitize_act(act, None, line_index=0, character="测试") == {"motion": "nod", "fx": "heart"}


@pytest.mark.parametrize(("act", "kept"), [
    *[({"move": move}, {"move": move}) for move in MOVES], ({"move": "fly"}, {}),
    ({"scene": "school/gate"}, {"scene": "school/gate"}), ({"scene": "gate"}, {"scene": "school/gate"}),
    ({"scene": "校门"}, {"scene": "school/gate"}),
    ({"scene": "海边"}, {"scene": "school/sea"}),  # the character's own work wins
    ({"scene": "游乐园门口"}, {"scene": "cafe/park"}), ({"scene": "cafe/park"}, {"scene": "cafe/park"}),
    ({"scene": "水族馆"}, {"place": "水族馆"}), ({"scene": "枣的房间"}, {"place": "枣的房间"}),
    ({"scene": "cafe/mars"}, {}), ({"scene": "../secret"}, {}), ({"scene": 3}, {}), ({"scene": "去" * 21}, {}),
])
def test_a_place_or_a_move_is_read_as_the_model_wrote_it(act, kept):
    menu = build_acting_menu(_portrait(only={"smile": "微笑"}), scenes=[("school/gate", "校门"), ("school/sea", "海边")])
    menu["other_scenes"] = other_work_scenes([
        Background(work, bg, name, {}) for work, bg, name in (
            ("school", "gate", "校门"), ("cafe", "park", "游乐园"), ("cafe", "sea", "海边"), ("cafe", "room", "枣的房间"))
    ], menu["scenes"])
    line, _ = validate_line({"zh": "走。", "emotion": "happy", "act": act})
    assert sanitize_act(line.act, menu, line_index=0, character="夏目") == kept
    contract = render_lines_contract(menu)
    assert "school/gate（校门）、school/sea（海边）" in contract and "scene" not in render_lines_contract(None)


def _turn(*lines) -> ChatMessage:
    return ChatMessage(role="assistant", content=json.dumps(
        {"lines": [{"zh": "嗯", "emotion": emotion, "act": {"pose": pose} if pose else {}} for pose, emotion in lines]}))


def test_rest_counts_turns_since_the_pose_changed():
    for turns, count, emotion in (
        ([_turn((None, "happy")), _turn((None, "sad"))], 2, "sad"),
        ([_turn(("b", "shy")), _turn(("a", "shy")), _turn((None, "cool"))], 2, "cool"),
        ([_turn(("a", "shy"), ("b", "happy"))], 0, "happy"), ([ChatMessage(role="assistant", content="旧格式")], 0, None),
    ):
        history = [message for turn in turns for message in (ChatMessage(role="user", content="嗯"), turn)]
        assert pose_rest(history) == {"turns": count, "emotion": emotion}


async def _staged(lines, field, **menu):
    """Publishes (words, emotion, act) lines the way the stream does; returns ``field`` of every act."""
    run = SimpleNamespace(
        current_pose=None, current_scene=None, move_added=False, pose_changes=0, pose_left=None,
        motion_used=field != "motion", lines=[], event_queue=None, cancel_event=None, shutdown_event=None,
        parser=SimpleNamespace(reply_generation=0, line_scanner=SimpleNamespace(format="lines")))
    stage = SimpleNamespace(
        acting_menu={**MENU, **menu}, character_name="夏目", _put_with_cancel=AsyncMock(return_value=True))
    for index, (zh, emotion, act) in enumerate(lines):
        await publish_line(stage, run, {"index": index, "zh": zh, "emotion": emotion, "act": dict(act)})
    return [line["act"].get(field) for line in run.lines]


@pytest.mark.parametrize(("turns", "last", "lines", "poses"), [
    (0, None, [("angry", {})], [None]),  # a new chat starts in its own pose
    (1, "happy", [("angry", {})], [None]),  # changing on every reply looks like hopping
    (2, "happy", [("happy", {})], [None]), (3, "happy", [("happy", {})], ["a2"]),
    (2, "happy", [("shy", {"face": "生气"})], ["a2"]),  # never at the cost of the expression
    (2, "happy", [("happy", {}), ("angry", {}), ("shy", {})], [None, "a2", None]),
    (2, "happy", [("happy", {"pose": "b"}), ("angry", {})], ["b", None]),
    (2, "happy", [("shy", {"pose": "a"})], ["b"]),  # repeating the current pose is standing still too
    (2, "happy", [("shy", {}), ("shy", {"pose": "a"})], ["b", None]),  # no twitching back to the pose just left
    (2, "happy", [("shy", {"pose": pose}) for pose in ("b", "a2", "a")], ["b", "a2", None]),
    (2, "happy", [("shy", {}), ("shy", {"pose": "a", "face": "生气"})], ["b", "a"]),  # unless only it has the face
])
async def test_a_pose_changes_once_a_reply_with_the_emotion_or_after_a_while(turns, last, lines, poses):
    rest = {"turns": turns, "emotion": last}
    assert await _staged([("那个", *line) for line in lines], "pose", pose_rest=rest) == poses
    assert due_pose({**MENU, "pose_rest": rest}, "b", emotion="shy", face=None) != "bh", "hair comes loose"


@pytest.mark.parametrize(("zh", "emotion", "motion"), [
    ("嗯，我知道了。", "gentle", "nod"), ("诶？真的吗？", "happy", "startle"), ("唉，又来了。", "sad", "sigh"),
    ("不行，绝对不行。", "angry", "head-shake"), ("不要忘了带伞。", "gentle", None), ("最喜欢你了！", "happy", "bounce"),
    ("那个……其实……", "shy", "fidget"), ("今天天气不错。", "gentle", None),
])
async def test_words_ask_for_one_small_motion_per_reply(zh, emotion, motion):
    assert cue_motion(zh, emotion) == motion
    both = await _staged([(zh, emotion, {}), ("太好了！", "happy", {})], "motion")
    assert both == ([motion, None] if motion else [None, "bounce"])
    assert await _staged([("那个", "happy", {"motion": "lean-in"}), (zh, emotion, {})], "motion") == ["lean-in", None]


PLACES = {
    "scenes": ["cafe/amusement_park"], "other_scenes": {"sea/seaside": "海边", "sea/park": "公园"},
    "scene_names": {
        "cafe/amusement_park": "游乐园", "cafe/hall": "咖啡店内", "cafe/station": "车站前", "cafe/shrine": "神社",
        "cafe/approach": "神社参道", "cafe/front": "咖啡店门前"},
}


def _target(text, *before, current="cafe/hall"):
    said = [ChatMessage(role="user", content=before[0]), ChatMessage(role="assistant", content=json.dumps(
        {"lines": [{"zh": before[1]}]}))] if before else []
    proposal = find_move_proposal(text, said, PLACES, current=current)
    return proposal and (proposal.get("scene") or proposal["place"])


@pytest.mark.parametrize(("text", "target"), [
    ("我们去游乐园吧", "cafe/amusement_park"), ("要不要一起去公园？", "sea/park"), ("我们去海边走走", "sea/seaside"),
    ("去神社参道看看吧", "cafe/approach"), ("走吧，去车站", "cafe/station"), ("游乐园到了！", "cafe/amusement_park"), ("我们去水族馆吧", "水族馆"),
    ("你上次去游乐园是什么时候？", None), ("下周末想去游乐园，你觉得呢？", None), ("我们聊聊游乐园吧", None), ("不想去游乐园", None),
    ("你一个人去商场吧", None), ("我们别去游乐园了", None), ("今天我和朋友去了游乐园", None), ("我去学校了，咱们晚点聊", None),
    ("我们去吃饭吧", None),
])
def test_a_proposal_names_the_place(text, target):
    assert _target(text) == target


def test_going_back_staying_and_agreeing():
    assert _target("走，回店里去", current="cafe/amusement_park") == "cafe/hall"
    assert _target("我们去游乐园吧", current="cafe/amusement_park") is None
    assert _target("好啊，现在就出发", "我们去游乐园吧", "诶？现在吗？") == "cafe/amusement_park"
    offered = ("好无聊", "要不要一起去海边？")
    assert _target("好啊", *offered) == "sea/seaside"
    assert _target("不了，好累", *offered) is None and _target("好啊，明天吧", *offered) is None
    sure = [find_move_proposal(text, [], PLACES, current=None)["certain"] for text in ("游乐园到了！", "走吧，去车站", "去神社吧")]
    assert sure == [True, True, False]
    assert '"scene": "水族馆"' in format_move_hint({"place": "水族馆", "name": "水族馆"})


@pytest.mark.parametrize(("answer", "words"), [
    ("go", ["好啊，我们走吧！", "真拿你没办法，陪你去就是了。", "哇，太棒了，我最喜欢游乐园了！", "准备好了吗？出发！",
            "好的！那我陪你去吧～不过我是死神哦，所以不能一直陪着你～", "我可是超级吃货呢！怎么能不去呢～"]),
    ("stay", ["好呀，不过今天不行。", "不要，太幼稚了。", "下次一起去吧。", "没办法，店里走不开。", "我最喜欢待在店里了。"]),
    (None, ["诶，真的要去吗？", "要不要一起去散个步？听说那里的风特别清爽呢～", "好无聊的提议。"]),
])
def test_the_characters_words_decide(answer, words):
    for zh in words:
        assert reads_as({"scene": "x", "name": "游乐园"}, zh) == answer, zh


async def test_the_stage_moves_once_when_the_model_writes_no_scene():
    async def scenes(*lines, field="scene", proposal=None):
        return await _staged([(zh, "gentle", act) for zh, act in lines], field, **{
            **PLACES, "scenes": list(PLACES["scene_names"]), "current_scene": "cafe/hall", "pose_rest": None,
            "move_proposal": proposal or {"scene": "cafe/amusement_park", "name": "游乐园", "certain": False}})

    park, home = "cafe/amusement_park", "cafe/hall"
    assert await scenes(("诶？", {}), ("我们走吧！", {}), ("到了，人好多。", {})) == [None, park, None]
    assert await scenes(("好啊。", {}), ("不过今天太晚了。", {}), ("嗯。", {})) == [park, home, None], "a change of mind goes back"
    assert await scenes(("才不去呢。", {}), ("你自己玩。", {})) == [None, None]
    assert await scenes(("走吧！", {"scene": home})) == [park], "writing the place they are still in is no move"
    assert await scenes(("走吧，先去神社。", {"scene": "cafe/shrine"}), ("到了。", {})) == ["cafe/shrine", None]
    assert await scenes(("人好多。", {}), proposal={"scene": park, "name": "游乐园", "certain": True}) == [park]
    aquarium = {"place": "水族馆", "name": "水族馆", "certain": False}
    assert await scenes(("走吧！", {}), field="place", proposal=aquarium) == ["水族馆"]


@pytest.fixture
async def told(isolate_test_database, tmp_path, monkeypatch):
    """What the model is told in a chat with 夏目, whose work has 38 backgrounds, 旅人 without a work, or 栞."""
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    write_pack(tmp_path / "characters/natsume", "夏目", work="cafe")
    folder, ids = tmp_path / "backgrounds/cafe", [f"bg_{i:02d}" for i in range(38)]
    folder.mkdir(parents=True)
    for bg in ids:
        (folder / f"{bg}.webp").write_bytes(b"RIFF\x18\x00\x00\x00WEBPVP8L")
    backgrounds = [{"id": bg, "name": f"场景{bg[3:]}", "variants": {"day": f"{bg}.webp"}} for bg in ids]
    manifest = {"version": 1, "work": "cafe", "name": "cafe", "default": "bg_20", "backgrounds": backgrounds}
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    async with get_db(isolate_test_database) as conn:
        for name in ("夏目", "旅人", "澄川 栞"):
            await add_chat(conn, name, await add_voice(conn, name))
        await conn.execute("UPDATE voice_profiles SET package_id = 'builtin_shiori' WHERE name = '澄川 栞'")

        async def told(prompt="接下来呢", who="夏目", **settings):
            await conn.execute("UPDATE sessions SET settings_json = ?", (json.dumps(settings),))
            return await asked_model(isolate_test_database, conn, who, prompt)

        async def says(zh, **act):
            line = {"index": 0, "zh": zh, "ja": "", "emotion": "happy", "act": act,
                    "audio": {"status": "skipped", "chunks": []}}
            await conn.execute("INSERT INTO messages(session_id, role, content_chinese, lines_json)"
                               " VALUES('夏目', 'assistant', ?, ?)", (zh, json.dumps([line])))
            await conn.commit()

        told.says, told.db = says, isolate_test_database
        yield told


async def test_the_model_knows_every_place_and_where_the_story_is(told):
    opening = await told()
    assert len(opening.menu["scenes"]) == 38 and "cafe/bg_37（场景37）" in opening[0].content
    assert "你和玩家现在在「场景20」" in opening[0].content, "the pack's default, as on stage"
    await told.says("走吧。", scene="cafe/bg_37", pose="b")
    await told.says("要不要一起去场景09？")
    assert await get_recent_pose(told.db, "夏目") == "b", "the next reply starts in the pose this one ended in"
    agreed = await told("好啊")
    assert "【情绪连续性】" in agreed[0].content and agreed.menu["move_proposal"]["scene"] == "cafe/bg_09"
    for i in range(60):
        await told.says(f"回答{i}。")
    assert "你和玩家现在在「场景37」" in (await told())[0].content
    await told.says("到了。", place="水族馆")
    moving = await told("我们去场景03吧")
    assert "你和玩家现在在「水族馆」" in moving[0].content and '"scene": "cafe/bg_03"' in moving[0].content
    assert (moving.menu["move_proposal"]["scene"], moving.menu["current_scene"]) == ("cafe/bg_03", "水族馆")

    # A background chosen by hand stays, so no other place is offered; one no longer installed is as good as none.
    pinned = await told(advBackground="cafe/bg_05")
    assert "你和玩家现在在「场景05」" in pinned[0].content and "scenes" not in pinned.menu
    plain = await told(advBackground="none")
    assert "【当前地点】" not in plain[0].content and "scenes" not in plain.menu
    assert "现在在「水族馆」" in (await told(advBackground="cafe/deleted"))[0].content


async def test_a_character_without_a_work_starts_nowhere_and_the_built_in_one_at_her_seaside(told, monkeypatch):
    guest = (await told(who="旅人"))[0].content
    assert "cafe/bg_01（场景01）" in guest and "【当前地点】" not in guest
    shiori = (await told(who="澄川 栞"))[0].content
    assert "你和玩家现在在「海边黄昏」" in shiori and "builtin_shiori/seaside_sunset（海边黄昏）、cafe/bg_00" in shiori
    monkeypatch.setattr(context_builder, "_build_acting_menu", lambda *_: {**MENU, "poses": ["a", "b"]})
    await told.says("嗯。", pose="a")
    assert (await told()).menu["pose_rest"] == {"turns": 1, "emotion": "happy"}, "so the pose changes after a while"


async def test_with_no_backgrounds_installed_everyone_is_at_the_seaside_that_comes_with_the_app(told, tmp_path):
    shutil.rmtree(tmp_path / "backgrounds")
    for who in ("夏目", "旅人"):
        opening = await told(who=who)
        assert opening.menu["scenes"] == ["builtin_shiori/seaside_sunset"]
        assert "你和玩家现在在「海边黄昏」" in opening[0].content
    plain = await told(advBackground="none")
    assert "【当前地点】" not in plain[0].content and "scenes" not in plain.menu
    await told.says("到了。", place="教室")
    assert "你和玩家现在在「教室」" in (await told())[0].content, "the story can still leave"
