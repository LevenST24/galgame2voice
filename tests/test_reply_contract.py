"""P2b reply contract, old-format stripping, history replay and old-mode compatibility."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest

from galgame2voice import config
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import ChatRequest, set_chat_service
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_pipelines.acting_menu import build_acting_menu
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.chat_pipelines.line_scanner import EMOTIONS, FX, MOTIONS, LineScanner
from galgame2voice.services.chat_pipelines.reply_contract import (
    format_lines_turn,
    render_lines_contract,
    strip_old_format_block,
)
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.session_manager import SessionManager, SessionTurn
from galgame2voice.services.streaming_parser import StreamingBilingualParser

MENU = {
    "outfit": "uniform", "faces": ["微笑", "生气"], "face_ids": {"微笑": ["smile"], "生气": ["angry"]},
    "poses": [], "blush": True, "motions": list(MOTIONS), "fx": list(FX),
}

SYNTHETIC_TEMPLATE_SECTION = (
    "【输出契约与情绪控制】\n"
    "重要：你必须严格输出如下 JSON 格式，在最开头根据语境动态决定语音推理参数（示例参数），"
    "不要输出任何多余文字、不要加 markdown 代码块标记：\n"
    '{"tts": {"speed": 1.0, "temp": 0.85, "emotion": "gentle"}, '
    '"chinese": "显示给玩家的中文台词", "japanese": "对应的口语化日文台词"}'
)

# Fixed fixture captured from the legacy bilingual contract, not recomputed.
HEAD_OLD_CONTRACT_ADDITION = (
    "【输出格式】请始终只输出如下 JSON，不要包含 Markdown 标记或多余文字。"
    "在最开头根据语境动态决定语音推理参数（speed 语速: 0.5~1.5, temp 温度: 0.60~1.20, "
    "emotion 情绪: gentle|shy|happy|tsundere|cool|sad|angry）；japanese 是与 chinese 意思一致、"
    "适合配音朗读的口语化日语：\n"
    '{"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, '
    '"chinese": "给玩家看的中文内容", "japanese": "对应的口语化日语音频台词"}'
)

SESSION = SimpleNamespace(user_id="user-1")


@pytest.fixture(autouse=True)
def _artwork_without_scenes(monkeypatch):
    """These tests are about the reply contract, so the bundled background adds no place to it."""
    monkeypatch.setattr(context_builder, "with_bundled_scene", lambda menu: menu)


def _stored_line(index, zh, ja, emotion, act, audio_status="ready"):
    return {"index": index, "zh": zh, "ja": ja, "emotion": emotion, "act": act,
            "audio": {"status": audio_status, "chunks": []}}


def _assistant_turn(zh, ja, emotion, lines=None):
    return SessionTurn(role="assistant", content_chinese=zh, content_japanese=ja, emotion=emotion, lines=lines)


def _profile(name="测试角色", system_prompt="你是测试角色。", id=1):
    return SimpleNamespace(id=id, name=name, system_prompt=system_prompt)


async def _build_ctx(db_path, session_id, **kwargs):
    kwargs.setdefault("session", SESSION)
    async with get_db(db_path) as conn:
        return await build_chat_context(conn=conn, session_id=session_id, user_prompt="你好",
                                        session_manager=SessionManager(db_path), memory_service=None, **kwargs)


def _patch_portrait(monkeypatch, portrait, get_char=None):
    package = SimpleNamespace(folder=Path("synthetic-pack"))
    manager = SimpleNamespace(get_character=get_char or (lambda name: package))
    monkeypatch.setattr(context_builder, "get_character_manager", lambda: manager)
    monkeypatch.setattr(context_builder, "load_portrait_manifest", lambda folder: portrait)


def _patch_menu(monkeypatch, menu, outfits=None):
    monkeypatch.setattr(context_builder, "_build_acting_menu",
                        lambda name, outfit=None: (outfits.append(outfit) if outfits is not None else None) or menu)


@pytest.mark.parametrize("faces", [["微笑", "生气"], []])
def test_multiple_poses_are_optional_named_choices(faces):
    text = render_lines_contract({**MENU, "faces": faces, "poses": ["a", "b"], "pose_names": {"a": "站姿1", "b": "站姿2"}})
    assert json.loads(text.splitlines()[1])["lines"][0]["act"]["pose"] == "a"
    for phrase in ("pose 可省略", "只能取：a（站姿1）、b（站姿2）", "省略时保持当前姿势", "不要输出 index、audio 或 outfit。"):
        assert phrase in text
    assert "outfit 或 pose" not in text


def test_poses_drawn_with_different_faces_list_their_own():
    menu = {**MENU, "faces": ["微笑"], "poses": ["a", "a2", "b"],
            "look_faces": {"a": ["微笑", "生气"], "a2": ["微笑", "生气"], "b": ["微笑", "惊讶"]}}
    text = render_lines_contract(menu)
    assert "写表情名，不写姿势代号，只能取：微笑、生气（pose 是 a、a2 时）；微笑、惊讶（pose 是 b 时）。" in text
    assert "只能取：微笑。" not in text
    # No expression in common is still a full list for each pose.
    apart = render_lines_contract({**menu, "faces": [], "look_faces": {"a": ["生气"], "a2": ["生气"], "b": ["惊讶"]}})
    assert "生气（pose 是 a、a2 时）；惊讶（pose 是 b 时）。" in apart
    assert json.loads(apart.splitlines()[1])["lines"][0]["act"] == {"face": "表情标签", "pose": "a"}
    # Poses that share every expression need one list only.
    same = render_lines_contract({**menu, "look_faces": {pose: ["微笑"] for pose in ("a", "a2", "b")}})
    assert "face 通常每行都给出，只能取：微笑。" in same


@pytest.mark.parametrize("poses", [[], ["a"]])
def test_fewer_than_two_poses_keep_exact_contract(poses):
    expected = (
        "【输出格式】请始终只输出如下 JSON，不要包含 Markdown 标记或多余文字：\n"
        '{"lines": ['
        '{"zh": "给玩家看的中文台词", "ja": "意思相同的口语化日语台词", '
        '"emotion": "gentle", "act": {"face": "表情标签"}}]}\n'
        f"每行只写一句适合配音朗读的话，zh 与 ja 意思一致；emotion 必填，只能是 {'|'.join(EMOTIONS)}。\n"
        "ja 里的中文人名、地名（包括玩家的名字）按发音写成片假名，不写汉字，例如 晓晓 写成 シャオシャオ；日文名字和 zh 照常写。\n"
        "第一行要短：先用一句完整的话回应玩家，ja 不超过 15 个字，其余内容从第二行接着说；"
        "每次换不同的开头，整条回复该多长还是多长。\n"
        "tts 可省略：省略时每句按自己的情绪自动调节语速和语气；只有整段需要统一语气时才写在 lines 前，"
        '如 "tts": {"speed": 1.0, "temp": 0.9, "emotion": "gentle"}，speed 0.5~1.5、temp 0.6~1.2。\n'
        "act 可省略；不要输出 index、audio、outfit 或 pose。\n"
        "face 通常每行都给出，只能取：微笑、生气。\n"
        "motion 是配合台词的小动作，一次回复用一两次，其余行不写；允许值：nod（点头）、bounce（雀跃）、startle（吓一跳）、"
        "sigh（叹气）、fidget（扭捏）、head-shake（摇头）、lean-in（凑近）、step-back（后仰）。\n"
        "move 可省略，只在人物真的移动时使用，不要每句都动：approach 走近一档、retreat 退后一档、closeup 特写、left 左移一档、right 右移一档、center 回到中间。\n"
        f"fx 很少使用，大多数行不写；允许值：{'、'.join(FX)}。\n"
        "blush 仅在需要时设为 true，省略或 false 表示不添加。\n"
        'remember 可省略，写在 lines 后面：玩家这次说了自己的、以后还用得上的事（生日、家人宠物、住处、工作学业、近期安排、重要经历）时，'
        '写 "remember": {"事情名称": "玩家说的内容"}，最多 2 条；'
        '只记玩家亲口说的，闲聊、一时的心情和已经记住的不写，情况变了就用同一个名字写新的。\n'
        'choices 可省略，仅在剧情面临明显分支选择时附在 lines 外层，给 2~3 条简短玩家选项（如 ["答应一起去", "先问问原因"]），普通对话不要输出。'
    )
    assert render_lines_contract({**MENU, "poses": poses, "pose_names": {"a": "站姿1"}}) == expected


def test_blush_is_offered_only_when_available_and_no_menu_offers_no_face():
    assert "blush 仅在需要时设为 true" in render_lines_contract(MENU)
    assert "blush 仅在需要时设为 true" not in render_lines_contract({**MENU, "blush": False})
    text = render_lines_contract(None)
    assert "face" not in text and "blush" not in text and "微笑" not in text
    for token in MOTIONS + FX:
        assert token in text


def _headerless_variant():
    section = SYNTHETIC_TEMPLATE_SECTION.split("\n", 1)[1]
    section = section.replace('"speed": 1.0', '"speed": 1.1').replace('"emotion": "gentle"', '"emotion": "happy"')
    return "合成角色。\n\n" + section + "\n\n要求：\n1. 合成规则。"


@pytest.mark.parametrize("prompt, expected", [
    ("你是测试角色。\n\n" + HEAD_OLD_CONTRACT_ADDITION, "你是测试角色。"),
    (HEAD_OLD_CONTRACT_ADDITION, ""),
    (_headerless_variant(), "合成角色。\n\n要求：\n1. 合成规则。"),
    ("你是测试角色。\n没有格式段。", "你是测试角色。\n没有格式段。"),
    ("角色。\n重要：你必须严格输出如下 JSON 格式，但没有结尾。", "角色。\n重要：你必须严格输出如下 JSON 格式，但没有结尾。"),
], ids=["bilingual", "bilingual-only", "headerless", "no-markers", "start-without-end"])
def test_strip_old_format_block(prompt, expected):
    assert strip_old_format_block(prompt) == expected


def test_stored_lines_are_replayed_without_index_or_audio():
    lines = [
        _stored_line(0, "早上好。", "おはよう。", "happy", {"face": "微笑", "motion": "nod"}, "ready"),
        _stored_line(1, "再见。", "さようなら。", "gentle", {}, "skipped"),
    ]
    raw = format_lines_turn(lines, chinese="早上好。再见。", japanese="おはよう。さようなら。", emotion="happy", tts=None)
    assert json.loads(raw) == {
        "lines": [
            {"zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {"face": "微笑", "motion": "nod"}},
            {"zh": "再见。", "ja": "さようなら。", "emotion": "gentle", "act": {}},
        ],
    }
    assert "index" not in raw and "audio" not in raw


def test_old_message_without_lines_is_built_from_text():
    payload = json.loads(format_lines_turn(None, chinese="你好。再见。", japanese="こんにちは。さようなら。",
                                           emotion="gentle", tts={"speed": 1.1, "temp": 0.8}))
    assert payload["tts"] == {"speed": 1.1, "temp": 0.8, "emotion": "gentle"}
    assert [line["zh"] for line in payload["lines"]] == ["你好。", "再见。"]
    assert [line["ja"] for line in payload["lines"]] == ["こんにちは。", "さようなら。"]
    assert all(line["act"] == {} for line in payload["lines"])
    # The tts emotion falls back to the turn emotion; a turn with no stored tts replays none.
    assert json.loads(format_lines_turn(None, chinese="你好。", japanese="こんにちは。", emotion="shy", tts={"speed": 0.9}))["tts"]["emotion"] == "shy"
    assert "tts" not in json.loads(format_lines_turn(None, chinese="你好。", japanese="こんにちは。", emotion="shy", tts=None))


def test_format_llm_messages_uses_lines_turn_by_default_and_for_old_alias(temp_db_path):
    sm = SessionManager(temp_db_path)
    history = [_assistant_turn("早上好呀", "おはようございます", "shy")]
    expected = [
        {"role": "system", "content": "你是测试角色。"},
        {"role": "assistant", "content": format_lines_turn(None, chinese="早上好呀", japanese="おはようございます", emotion="shy", tts=None)},
    ]
    assert sm.format_llm_messages("测试角色", history, system_template="你是{character_name}。") == expected
    assert sm.format_llm_messages("测试角色", history, system_template="你是{character_name}。", reply_format="old") == expected


async def test_build_chat_context_uses_lines_contract_by_default_and_for_old_alias(temp_db_path):
    profile = _profile(system_prompt="你是测试角色。\n\n" + HEAD_OLD_CONTRACT_ADDITION)
    for session_id, extra in (("lines-default", {}), ("lines-old-alias", {"reply_format": "old"})):
        messages = await _build_ctx(temp_db_path, session_id, active_profile=profile, **extra)
        assert [message.role for message in messages] == ["system", "user"]
        assert messages[0].content == "你是测试角色。\n\n" + context_builder.PERSONA_FORMAT_OVERRIDE + "\n" + render_lines_contract(None)
        assert messages[1].content == "你好"


@pytest.mark.parametrize("menu", [None, MENU])
async def test_default_persona_keeps_the_contract_example_valid_json(temp_db_path, monkeypatch, menu):
    """A voice with no persona uses DEFAULT_SYSTEM_TEMPLATE; filling in {character_name}
    used to turn the contract's }} into } and send the model a broken JSON example."""
    _patch_menu(monkeypatch, menu)
    messages = await _build_ctx(temp_db_path, "default-persona", active_profile=_profile(name="小夜", system_prompt=""))
    system = messages[0].content
    assert system.startswith("你是一个Galgame二次元伴侣角色【小夜】。")
    contract = render_lines_contract(menu)
    assert system.endswith(contract)
    json.loads(contract.splitlines()[1])


@pytest.mark.parametrize("persona", [
    '你是{character_name}。输出示例：\n{"lines": [{"zh": "早", "act": {"face": "微笑"}}]}',
    "你是{character_name}。请称呼玩家为{{user}}",
    "{{char}}是{{user}}的青梅竹马。",
])
async def test_saved_persona_reaches_the_model_with_its_braces(temp_db_path, monkeypatch, persona):
    """A persona saved in 角色人设 used to lose a brace of every {{ / }}: with {character_name}
    they were collapsed, without it the whole text went through str.format."""
    _patch_menu(monkeypatch, None)
    messages = await _build_ctx(temp_db_path, "persona-braces", active_profile=_profile(name="小夜", system_prompt=persona))
    system = messages[0].content
    assert system.startswith(persona.replace("{character_name}", "小夜") + "\n\n")
    assert system.endswith(render_lines_contract(None))


def test_helper_builds_the_menu_from_the_character_portrait(monkeypatch):
    portrait = {
        "default_costume": "uniform", "costumes": [{"id": "uniform"}],
        "sprites": {"uniform": {"smile": {"file": "smile.png"}}}, "faces": {"smile": {"label": "微笑", "blush": None}},
    }
    package = SimpleNamespace(folder=Path("synthetic-pack"))
    _patch_portrait(monkeypatch, portrait, lambda name: package if name == "测试角色" else None)
    assert context_builder._build_acting_menu("测试角色") == build_acting_menu(portrait)
    assert context_builder._build_acting_menu("不存在的角色") is None


def test_helper_builds_the_menu_for_the_selected_outfit(monkeypatch):
    outfits = []
    _patch_portrait(monkeypatch, {})
    monkeypatch.setattr(context_builder, "build_acting_menu", lambda portrait, outfit=None: outfits.append(outfit) or MENU)
    assert context_builder._build_acting_menu("测试角色", "casual") == MENU
    assert outfits == ["casual"]


async def test_build_chat_context_lines_mode_replaces_the_old_block(temp_db_path, monkeypatch):
    prompt = "你是合成测试角色，说话温柔。\n\n" + SYNTHETIC_TEMPLATE_SECTION + "\n\n要求：\n1. 只使用合成测试文本。"
    outfits = []
    _patch_menu(monkeypatch, MENU, outfits)
    messages = await _build_ctx(temp_db_path, "lines-mode", active_profile=_profile(system_prompt=prompt),
                                reply_format="lines", outfit="casual")
    assert outfits == ["casual"]
    assert messages.menu == MENU
    system = messages[0].content
    assert system.startswith("你是合成测试角色")
    assert "重要：你必须严格输出如下 JSON 格式" not in system and "显示给玩家的中文台词" not in system
    assert "只使用合成测试文本" in system
    assert system.endswith(render_lines_contract(MENU))


async def test_build_chat_context_lines_mode_without_a_menu(temp_db_path, monkeypatch):
    _patch_menu(monkeypatch, None)
    messages = await _build_ctx(temp_db_path, "lines-mode-no-menu", system_prompt_override="你是测试角色。",
                                session=SimpleNamespace(user_id="user-1", voice_profile_id=None), reply_format="lines")
    assert messages[0].content == "你是测试角色。\n\n" + context_builder.PERSONA_FORMAT_OVERRIDE + "\n" + render_lines_contract(None)


def test_format_llm_messages_lines_mode_replays_stored_lines(temp_db_path):
    history = [_assistant_turn("早上好呀", "おはようございます", "happy",
                               lines=[_stored_line(0, "早上好呀", "おはようございます", "happy", {"face": "微笑"})])]
    messages = SessionManager(temp_db_path).format_llm_messages(
        "测试角色", history, system_template="你是{character_name}。", reply_format="lines")
    assert json.loads(messages[1]["content"]) == {
        "lines": [{"zh": "早上好呀", "ja": "おはようございます", "emotion": "happy", "act": {"face": "微笑"}}],
    }


async def test_build_chat_messages_lines_mode_reads_stored_rows(tmp_path):
    db_path = tmp_path / "lines-history.db"
    await init_db(db_path)
    sm = SessionManager(db_path)
    await sm.add_turn("lines-history", "user", "你好。", "")
    await sm.add_turn("lines-history", "assistant", "你好。", "こんにちは。",
                      lines=[_stored_line(0, "你好。", "こんにちは。", "happy", {"face": "微笑"})])
    messages = await sm.build_chat_messages("lines-history", "下一句", character_name="测试角色",
                                            custom_system_prompt="你是测试角色。", reply_format="lines")
    assert [message.role for message in messages] == ["system", "user", "assistant", "user"]
    assert json.loads(messages[2].content)["lines"] == [{"zh": "你好。", "ja": "こんにちは。", "emotion": "happy", "act": {"face": "微笑"}}]


def _look(outfit, face):
    return {
        "pose": "a", "outfit": outfit, "crop": {"left": 0, "top": 0, "width": 500, "height": 800},
        "faceRect": {"x": 50, "y": 20, "width": 200, "height": 200}, "headAnchor": {"x": 150, "y": 20},
        "body": ["A/body"], "defaultFace": face, "faces": {face: {"layers": [f"A/face{face}"], "eyesClosed": False}},
    }


def _layer(name, rect, z):
    return {"canvas": "A", "file": f"layers/A/{name}.webp", "rect": rect, "z": z, "opacity": 1}


async def test_build_chat_context_caches_acting_menu_until_layers_json_changes(temp_db_path, tmp_path, monkeypatch):
    tiny_webp = b"RIFF\x18\x00\x00\x00WEBPVP8L\x0c\x00\x00\x00/\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    pkg_dir = tmp_path / "cached-pack"
    layers_dir = pkg_dir / "portrait" / "layers" / "A"
    layers_dir.mkdir(parents=True)
    for name in ("body.webp", "face01.webp", "face02.webp"):
        (layers_dir / name).write_bytes(tiny_webp)
    face_rect = {"x": 50, "y": 20, "width": 200, "height": 200}
    layers_data = {
        "version": 3, "defaultOutfit": "uniform", "defaultPose": "a",
        "canvases": {"A": {"width": 1000, "height": 1000}},
        "outfits": {"uniform": {"name": "校服", "icon": "🎒"}, "casual": {"name": "便服", "icon": "👗"}},
        "poses": {"a": {"name": "站姿", "canvas": "A"}},
        "faces": {
            "01": {"label": "平常", "emotion": "gentle", "weights": {"gentle": 3}},
            "02": {"label": "微笑", "emotion": "happy", "weights": {"happy": 3}},
        },
        "looks": {"a/uniform": _look("uniform", "01"), "a/casual": _look("casual", "02")},
        "layers": {
            "A/body": _layer("body", {"x": 0, "y": 0, "width": 500, "height": 800}, 0),
            "A/face01": _layer("face01", face_rect, 10),
            "A/face02": _layer("face02", face_rect, 10),
        },
    }
    layers_json = pkg_dir / "portrait" / "layers.json"
    layers_json.write_text(json.dumps(layers_data), encoding="utf-8")

    packages = {"测试角色": SimpleNamespace(folder=pkg_dir), "无立绘角色": SimpleNamespace(folder=tmp_path / "missing-portrait-pack")}
    monkeypatch.setattr(context_builder, "get_character_manager", lambda: SimpleNamespace(get_character=packages.get))
    load_calls = 0
    real_load = context_builder.load_portrait_manifest

    def counting_load(folder):
        nonlocal load_calls
        load_calls += 1
        return real_load(folder)

    monkeypatch.setattr(context_builder, "load_portrait_manifest", counting_load)
    profile = _profile()

    async def menu(session_id, outfit):
        return (await _build_ctx(temp_db_path, session_id, active_profile=profile, outfit=outfit)).menu

    # Missing portrait directory returns None and is not cached.
    missing_ctx = await _build_ctx(temp_db_path, "cache-missing", active_profile=_profile("无立绘角色", "你是无立绘角色。", 2))
    assert missing_ctx.menu is None
    assert load_calls == 1
    assert len(context_builder._ACTING_MENU_CACHE) == 0

    # Each character/outfit loads its manifest once.
    first, second = await menu("cache-s1", "uniform"), await menu("cache-s2", "uniform")
    assert load_calls == 2
    assert first["faces"] == ["平常"] and second == first
    casual_first, casual_second = await menu("cache-s3", "casual"), await menu("cache-s4", "casual")
    assert load_calls == 3
    assert casual_first["faces"] == ["微笑"] and casual_second == casual_first

    # Rewriting layers.json invalidates the cached menu and reloads.
    layers_data["faces"]["01"]["label"] = "温柔微笑"
    layers_data["looks"]["a/uniform"]["faces"]["02"] = {"layers": ["A/face02"], "eyesClosed": False}
    layers_json.write_text(json.dumps(layers_data, ensure_ascii=False), encoding="utf-8")
    updated = await _build_ctx(temp_db_path, "cache-s5", active_profile=profile, outfit="uniform")
    assert load_calls == 4
    assert updated.menu["faces"] == ["温柔微笑", "微笑"]
    assert "温柔微笑、微笑" in updated[0].content

    # Deleting the portrait directory stops returning the cached menu.
    shutil.rmtree(pkg_dir / "portrait")
    assert await menu("cache-s6", "uniform") is None


PACKAGED_PROMPT = (
    "你是夏目。\n【输出契约与情绪控制】\n"
    "重要：你必须严格输出如下 JSON 格式，不要输出任何多余文字：\n"
    '{"tts": {"speed": 1.0, "temp": 0.9, "emotion": "gentle"}, '
    '"chinese": "显示给玩家的中文台词", "japanese": "对应的口语化日文台词"}'
)


def test_the_contract_example_is_a_reply_the_parser_and_scanner_accept():
    example = render_lines_contract(None).splitlines()[1]
    parser, scanner = StreamingBilingualParser(), LineScanner()
    parser.feed_chunk(example)
    lines = scanner.feed(example)
    parser.finalize()
    assert scanner.finish().format == "lines"
    assert [(line.zh, line.ja, line.emotion) for line in lines] == [("给玩家看的中文台词", "意思相同的口语化日语台词", "gentle")]
    assert parser.tts_emotion is None


async def test_hand_written_personas_and_legacy_packaged_prompts_receive_lines_contract(tmp_path):
    db_file = tmp_path / "contract.db"
    await init_db(db_file)
    async with get_db(str(db_file)) as conn:
        def profile(name, prompt):
            return VoiceProfileCreate(
                name=name, gpt_weights_path=f"{name}.ckpt", sovits_weights_path=f"{name}.pth",
                ref_audio_path=f"{name}.wav", prompt_text="テスト", prompt_lang="ja", text_lang="ja", system_prompt=prompt,
            )

        custom = await crud.create_voice_profile(conn, profile("爱丽丝", "你是爱丽丝，说话温柔。"))
        packaged = await crud.create_voice_profile(conn, profile("夏目", PACKAGED_PROMPT))
        service = ChatService(db_path=str(db_file))
        expected_contract = render_lines_contract(None)
        for prof in (custom, packaged):
            session = await crud.upsert_session(conn=conn, session_id=f"s{prof.id}", title="t", voice_profile_id=prof.id)
            for kwargs in ({}, {"reply_format": "old"}):
                messages = await service._prepare_messages(conn=conn, session_id=session.id, user_prompt="你好", session=session, **kwargs)
                system = messages[0].content
                assert messages[0].role == "system"
                assert prof.system_prompt.split("\n")[0] in system
                assert expected_contract in system, prof.name
                assert system.count("【输出格式】") == 1, prof.name
                assert '"chinese"' not in system, prof.name


_LINES = [
    {"index": 900, "zh": '你好，"小猫"。\\路径\n下一句😀', "ja": 'こんにちは、猫です。次です。😀',
     "emotion": "shy", "act": {"face": "smile", "motion": "nod", "blush": False}},
    {"zh": "再见。", "ja": "さようなら。", "emotion": "cool", "act": {"fx": None}},
]


def _parse_sse_frames(raw):
    frames = []
    for block in raw.split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        ev_type, data_lines = "message", []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_type = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        if data_lines:
            frames.append({"event": ev_type, "data": json.loads("\n".join(data_lines))})
    return frames


def test_request_format_defaults_and_validation():
    assert ChatRequest(prompt="hi").reply_format == "lines"
    for value in ("old", "lines"):
        assert ChatRequest(prompt="hi", reply_format=value).reply_format == value
    with pytest.raises(ValidationError):
        ChatRequest(prompt="hi", reply_format="invalid")


async def test_explicit_old_reply_format_uses_lines_contract_and_parser_without_422(tmp_path, monkeypatch):
    db_file, audio_dir = tmp_path / "explicit-old.db", tmp_path / "audio"
    audio_dir.mkdir()
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_file))
    await init_db(db_file)
    captured_messages = []

    async def stream_tokens(messages, *args, **kwargs):
        captured_messages.append(list(messages))
        yield json.dumps({"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, "lines": _LINES}, ensure_ascii=False)

    wav_path = audio_dir / "line.wav"
    wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    tts = SimpleNamespace(audio_dir=audio_dir, synthesize_to_file=AsyncMock(return_value=("/audio/line.wav", wav_path, {})))
    service = ChatService(db_path=db_file, tts_service=tts)
    service._get_active_llm_adapter = AsyncMock(
        return_value=(SimpleNamespace(stream_chat=stream_tokens, api_key="sk-test"), "mock-model", "deepseek"))
    service._extract_memory_safe = AsyncMock()
    # Keep the data directory the database was seeded in. Without DPAPI (Linux, macOS) the seeded console token is
    # encrypted with the master key file in that directory, and decrypting it elsewhere raises MasterKeyError.
    data_dir = config.get_settings().data_dir
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(audio_dir=audio_dir, data_dir=data_dir))
    app = create_app()
    set_chat_service(service)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
            resp = await client.post("/api/chat/stream", json={"prompt": "旧标签页发来的请求", "session_id": "s_old_tab", "reply_format": "old"})
            assert resp.status_code == 200, resp.text
            events = _parse_sse_frames(resp.text)
            assert len(captured_messages) == 1
            sys_prompt = captured_messages[0][0].content
            assert '"lines":' in sys_prompt and '"chinese":' not in sys_prompt
            assert [e["data"]["zh"] for e in events if e["event"] == "line"] == [item["zh"] for item in _LINES]
            done = next(e["data"] for e in events if e["event"] == "done")
            assert done["reply_format"] == "lines"
            assert [item["zh"] for item in done["lines"]] == [item["zh"] for item in _LINES]

            # Second turn with explicit "old" also replays assistant history in lines JSON
            resp2 = await client.post("/api/chat/stream", json={"prompt": "第二轮请求", "session_id": "s_old_tab", "reply_format": "old"})
            assert resp2.status_code == 200, resp2.text
            assistant_ctx = [m for m in captured_messages[1] if m.role == "assistant"]
            assert len(assistant_ctx) == 1
            replayed = json.loads(assistant_ctx[0].content)
            assert "lines" in replayed and "chinese" not in replayed
    finally:
        set_chat_service(None)
        await service.aclose()
