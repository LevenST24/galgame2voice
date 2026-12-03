"""P2b reply contract, old-format stripping, history replay and old-mode compatibility."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_pipelines.acting_menu import build_acting_menu
from galgame2voice.services.chat_pipelines.context_builder import (
    build_chat_context,
)
from galgame2voice.services.chat_pipelines.line_scanner import EMOTIONS, FX, MOTIONS
from galgame2voice.services.chat_pipelines.reply_contract import (
    format_lines_turn,
    render_lines_contract,
    strip_old_format_block,
)
from galgame2voice.services.session_manager import SessionManager, SessionTurn

MENU = {
    "outfit": "uniform",
    "faces": ["微笑", "生气"],
    "face_ids": {"微笑": ["smile"], "生气": ["angry"]},
    "poses": [],
    "blush": True,
    "motions": list(MOTIONS),
    "fx": list(FX),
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


def _stored_line(index: int, zh: str, ja: str, emotion: str, act: dict, audio_status: str = "ready") -> dict:
    return {
        "index": index,
        "zh": zh,
        "ja": ja,
        "emotion": emotion,
        "act": act,
        "audio": {"status": audio_status, "chunks": []},
    }


def _assistant_turn(zh: str, ja: str, emotion: str, lines: list[dict] | None = None) -> SessionTurn:
    return SessionTurn(
        role="assistant",
        content_chinese=zh,
        content_japanese=ja,
        emotion=emotion,
        lines=lines,
    )


async def _build_ctx(db_path, session_id: str, **kwargs):
    sm = SessionManager(db_path)
    async with get_db(db_path) as conn:
        return await build_chat_context(
            conn=conn,
            session_id=session_id,
            user_prompt="你好",
            session_manager=sm,
            memory_service=None,
            **kwargs,
        )


def _patch_portrait(monkeypatch, portrait: dict, get_char=None) -> None:
    package = SimpleNamespace(folder=Path("synthetic-pack"))
    manager = SimpleNamespace(get_character=get_char or (lambda name: package))
    monkeypatch.setattr(context_builder, "get_character_manager", lambda: manager)
    monkeypatch.setattr(context_builder, "load_portrait_manifest", lambda folder: portrait)


class TestRenderLinesContract:
    @pytest.mark.parametrize("faces", [["微笑", "生气"], []])
    def test_multiple_poses_are_optional_named_choices(self, faces):
        text = render_lines_contract({**MENU, "faces": faces, "poses": ["a", "b"],
                                      "pose_names": {"a": "站姿1", "b": "站姿2"}})
        example = json.loads(text.splitlines()[1])
        assert example["lines"][0]["act"]["pose"] == "a"
        assert "pose 可省略" in text
        assert "只能取：a（站姿1）、b（站姿2）" in text
        assert "省略时保持当前姿势" in text
        assert "不要输出 index、audio 或 outfit。" in text
        assert "outfit 或 pose" not in text

    @pytest.mark.parametrize("poses", [[], ["a"]])
    def test_fewer_than_two_poses_keep_exact_contract(self, poses):
        expected = (
            "【输出格式】请始终只输出如下 JSON，不要包含 Markdown 标记或多余文字：\n"
            '{"lines": ['
            '{"zh": "给玩家看的中文台词", "ja": "意思相同的口语化日语台词", '
            '"emotion": "gentle", "act": {"face": "表情标签"}}]}\n'
            f"每行只写一句适合配音朗读的话，zh 与 ja 意思一致；emotion 必填，只能是 {'|'.join(EMOTIONS)}。\n"
            "tts 可省略：省略时每句按自己的情绪自动调节语速和语气；只有整段需要统一语气时才写在 lines 前，"
            '如 "tts": {"speed": 1.0, "temp": 0.9, "emotion": "gentle"}，speed 0.5~1.5、temp 0.6~1.2。\n'
            "act 可省略；不要输出 index、audio、outfit 或 pose。\n"
            "face 通常每行都给出，只能取：微笑、生气。\n"
            f"motion 很少使用，大多数行不写；允许值：{'、'.join(MOTIONS)}。\n"
            "move 可省略，只在人物真的移动时使用，不要每句都动：approach 走近一档、retreat 退后一档、closeup 特写、left 左移一档、right 右移一档、center 回到中间。\n"
            f"fx 很少使用，大多数行不写；允许值：{'、'.join(FX)}。\n"
            "blush 仅在需要时设为 true，省略或 false 表示不添加。"
        )
        assert render_lines_contract({**MENU, "poses": poses, "pose_names": {"a": "站姿1"}}) == expected


    def test_blush_is_offered_only_when_available(self):
        assert "blush 仅在需要时设为 true" in render_lines_contract(MENU)
        assert "blush 仅在需要时设为 true" not in render_lines_contract({**MENU, "blush": False})

    def test_without_menu_no_face_is_offered(self):
        text = render_lines_contract(None)

        assert "face" not in text
        assert "blush" not in text
        assert "微笑" not in text
        for token in MOTIONS + FX:
            assert token in text


class TestStripOldFormatBlock:
    def test_removes_the_bilingual_contract(self):
        prompt = "你是测试角色。\n\n" + HEAD_OLD_CONTRACT_ADDITION
        assert strip_old_format_block(prompt) == "你是测试角色。"
        assert strip_old_format_block(HEAD_OLD_CONTRACT_ADDITION) == ""


    def test_removes_the_headerless_variant_with_different_numbers(self):
        section = SYNTHETIC_TEMPLATE_SECTION.split("\n", 1)[1]
        section = section.replace('"speed": 1.0', '"speed": 1.1')
        section = section.replace('"emotion": "gentle"', '"emotion": "happy"')
        prompt = "合成角色。\n\n" + section + "\n\n要求：\n1. 合成规则。"

        stripped = strip_old_format_block(prompt)

        assert stripped == "合成角色。\n\n要求：\n1. 合成规则。"

    def test_prompt_without_markers_is_returned_unchanged(self):
        prompt = "你是测试角色。\n没有格式段。"
        assert strip_old_format_block(prompt) == prompt

    def test_start_marker_without_end_marker_is_returned_unchanged(self):
        prompt = "角色。\n重要：你必须严格输出如下 JSON 格式，但没有结尾。"
        assert strip_old_format_block(prompt) == prompt


class TestFormatLinesTurn:
    def test_stored_lines_are_replayed_without_index_or_audio(self):
        lines = [
            _stored_line(0, "早上好。", "おはよう。", "happy", {"face": "微笑", "motion": "nod"}, "ready"),
            _stored_line(1, "再见。", "さようなら。", "gentle", {}, "skipped"),
        ]

        raw = format_lines_turn(
            lines,
            chinese="早上好。再见。",
            japanese="おはよう。さようなら。",
            emotion="happy",
            tts=None,
        )

        payload = json.loads(raw)
        assert payload == {
            "lines": [
                {"zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {"face": "微笑", "motion": "nod"}},
                {"zh": "再见。", "ja": "さようなら。", "emotion": "gentle", "act": {}},
            ],
        }
        assert "index" not in raw
        assert "audio" not in raw

    def test_old_message_without_lines_is_built_from_text(self):
        raw = format_lines_turn(
            None,
            chinese="你好。再见。",
            japanese="こんにちは。さようなら。",
            emotion="gentle",
            tts={"speed": 1.1, "temp": 0.8},
        )

        payload = json.loads(raw)
        assert payload["tts"] == {"speed": 1.1, "temp": 0.8, "emotion": "gentle"}
        assert [line["zh"] for line in payload["lines"]] == ["你好。", "再见。"]
        assert [line["ja"] for line in payload["lines"]] == ["こんにちは。", "さようなら。"]
        assert all(line["act"] == {} for line in payload["lines"])

    def test_tts_emotion_falls_back_to_the_turn_emotion(self):
        raw = format_lines_turn(None, chinese="你好。", japanese="こんにちは。", emotion="shy", tts={"speed": 0.9})
        assert json.loads(raw)["tts"]["emotion"] == "shy"

    def test_no_stored_tts_replays_no_tts(self):
        raw = format_lines_turn(None, chinese="你好。", japanese="こんにちは。", emotion="shy", tts=None)
        assert "tts" not in json.loads(raw)


class TestDefaultAndOldAliasUseLinesMode:
    def test_format_llm_messages_uses_lines_turn_by_default_and_for_old_alias(self, temp_db_path):
        sm = SessionManager(temp_db_path)
        history = [_assistant_turn("早上好呀", "おはようございます", "shy")]

        expected = [
            {"role": "system", "content": "你是测试角色。"},
            {
                "role": "assistant",
                "content": format_lines_turn(
                    None,
                    chinese="早上好呀",
                    japanese="おはようございます",
                    emotion="shy",
                    tts=None,
                ),
            },
        ]

        assert sm.format_llm_messages("测试角色", history, system_template="你是{character_name}。") == expected
        assert sm.format_llm_messages(
            "测试角色", history, system_template="你是{character_name}。", reply_format="old"
        ) == expected

    @pytest.mark.asyncio
    async def test_build_chat_context_uses_lines_contract_by_default_and_for_old_alias(self, temp_db_path):
        profile = SimpleNamespace(
            id=1,
            name="测试角色",
            system_prompt="你是测试角色。\n\n" + HEAD_OLD_CONTRACT_ADDITION,
        )
        session = SimpleNamespace(user_id="user-1")

        default_messages = await _build_ctx(temp_db_path, "lines-default", active_profile=profile, session=session)
        old_alias_messages = await _build_ctx(
            temp_db_path, "lines-old-alias", active_profile=profile, session=session, reply_format="old"
        )

        expected_system = "你是测试角色。\n\n" + context_builder.PERSONA_FORMAT_OVERRIDE + "\n" + render_lines_contract(None)
        for messages in (default_messages, old_alias_messages):
            assert [message.role for message in messages] == ["system", "user"]
            assert messages[0].content == expected_system
            assert messages[1].content == "你好"


    @pytest.mark.asyncio
    @pytest.mark.parametrize("menu", [None, MENU])
    async def test_default_persona_keeps_the_contract_example_valid_json(self, temp_db_path, monkeypatch, menu):
        """A voice with no persona uses DEFAULT_SYSTEM_TEMPLATE; filling in {character_name}
        used to turn the contract's }} into } and send the model a broken JSON example."""
        monkeypatch.setattr(context_builder, "_build_acting_menu", lambda name, outfit=None: menu)
        profile = SimpleNamespace(id=1, name="小夜", system_prompt="")
        session = SimpleNamespace(user_id="user-1")

        messages = await _build_ctx(temp_db_path, "default-persona", active_profile=profile, session=session)

        system = messages[0].content
        assert system.startswith("你是一个Galgame二次元伴侣角色【小夜】。")
        contract = render_lines_contract(menu)
        assert system.endswith(contract)
        json.loads(contract.splitlines()[1])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("persona", [
        '你是{character_name}。输出示例：\n{"lines": [{"zh": "早", "act": {"face": "微笑"}}]}',
        "你是{character_name}。请称呼玩家为{{user}}",
        "{{char}}是{{user}}的青梅竹马。",
    ])
    async def test_saved_persona_reaches_the_model_with_its_braces(self, temp_db_path, monkeypatch, persona):
        """A persona saved in 角色人设 used to lose a brace of every {{ / }}: with {character_name}
        they were collapsed, without it the whole text went through str.format."""
        monkeypatch.setattr(context_builder, "_build_acting_menu", lambda name, outfit=None: None)
        profile = SimpleNamespace(id=1, name="小夜", system_prompt=persona)
        session = SimpleNamespace(user_id="user-1")

        messages = await _build_ctx(temp_db_path, "persona-braces", active_profile=profile, session=session)

        system = messages[0].content
        assert system.startswith(persona.replace("{character_name}", "小夜") + "\n\n")
        assert system.endswith(render_lines_contract(None))


class TestLinesModeWiring:
    def test_helper_builds_the_menu_from_the_character_portrait(self, monkeypatch):
        portrait = {
            "default_costume": "uniform",
            "costumes": [{"id": "uniform"}],
            "sprites": {"uniform": {"smile": {"file": "smile.png"}}},
            "faces": {"smile": {"label": "微笑", "blush": None}},
        }
        package = SimpleNamespace(folder=Path("synthetic-pack"))
        _patch_portrait(monkeypatch, portrait, lambda name: package if name == "测试角色" else None)

        assert context_builder._build_acting_menu("测试角色") == build_acting_menu(portrait)
        assert context_builder._build_acting_menu("不存在的角色") is None

    def test_helper_builds_the_menu_for_the_selected_outfit(self, monkeypatch):
        outfits = []
        _patch_portrait(monkeypatch, {})
        monkeypatch.setattr(context_builder, "build_acting_menu", lambda portrait, outfit=None: outfits.append(outfit) or MENU)

        assert context_builder._build_acting_menu("测试角色", "casual") == MENU
        assert outfits == ["casual"]

    @pytest.mark.asyncio
    async def test_build_chat_context_lines_mode_replaces_the_old_block(self, temp_db_path, monkeypatch):
        prompt = (
            "你是合成测试角色，说话温柔。\n\n"
            + SYNTHETIC_TEMPLATE_SECTION
            + "\n\n要求：\n1. 只使用合成测试文本。"
        )
        profile = SimpleNamespace(id=1, name="测试角色", system_prompt=prompt)
        session = SimpleNamespace(user_id="user-1")
        outfits = []
        monkeypatch.setattr(context_builder, "_build_acting_menu", lambda name, outfit=None: outfits.append(outfit) or MENU)

        messages = await _build_ctx(
            temp_db_path,
            "lines-mode",
            active_profile=profile,
            session=session,
            reply_format="lines",
            outfit="casual",
        )

        assert outfits == ["casual"]
        assert messages.menu == MENU
        system = messages[0].content
        assert system.startswith("你是合成测试角色")
        assert "重要：你必须严格输出如下 JSON 格式" not in system
        assert "显示给玩家的中文台词" not in system
        assert "只使用合成测试文本" in system
        assert system.endswith(render_lines_contract(MENU))

    @pytest.mark.asyncio
    async def test_build_chat_context_lines_mode_without_a_menu(self, temp_db_path, monkeypatch):
        session = SimpleNamespace(user_id="user-1", voice_profile_id=None)
        monkeypatch.setattr(context_builder, "_build_acting_menu", lambda name, outfit=None: None)

        messages = await _build_ctx(
            temp_db_path,
            "lines-mode-no-menu",
            system_prompt_override="你是测试角色。",
            session=session,
            reply_format="lines",
        )

        assert messages[0].content == (
            "你是测试角色。\n\n" + context_builder.PERSONA_FORMAT_OVERRIDE + "\n" + render_lines_contract(None)
        )

    def test_format_llm_messages_lines_mode_replays_stored_lines(self, temp_db_path):
        sm = SessionManager(temp_db_path)
        history = [
            _assistant_turn(
                "早上好呀",
                "おはようございます",
                "happy",
                lines=[_stored_line(0, "早上好呀", "おはようございます", "happy", {"face": "微笑"})],
            )
        ]

        messages = sm.format_llm_messages(
            "测试角色", history, system_template="你是{character_name}。", reply_format="lines"
        )

        payload = json.loads(messages[1]["content"])
        assert payload == {
            "lines": [{"zh": "早上好呀", "ja": "おはようございます", "emotion": "happy", "act": {"face": "微笑"}}],
        }


    @pytest.mark.asyncio
    async def test_build_chat_messages_lines_mode_reads_stored_rows(self, tmp_path):
        db_path = tmp_path / "lines-history.db"
        await init_db(db_path)
        sm = SessionManager(db_path)
        stored = [_stored_line(0, "你好。", "こんにちは。", "happy", {"face": "微笑"})]
        await sm.add_turn("lines-history", "user", "你好。", "")
        await sm.add_turn("lines-history", "assistant", "你好。", "こんにちは。", lines=stored)

        messages = await sm.build_chat_messages(
            "lines-history",
            "下一句",
            character_name="测试角色",
            custom_system_prompt="你是测试角色。",
            reply_format="lines",
        )

        assert [message.role for message in messages] == ["system", "user", "assistant", "user"]
        payload = json.loads(messages[2].content)
        assert payload["lines"] == [
            {"zh": "你好。", "ja": "こんにちは。", "emotion": "happy", "act": {"face": "微笑"}}
        ]

    @pytest.mark.asyncio
    async def test_build_chat_context_caches_acting_menu_until_layers_json_changes(
        self, temp_db_path, tmp_path, monkeypatch
    ):
        tiny_webp = b"RIFF\x18\x00\x00\x00WEBPVP8L\x0c\x00\x00\x00/\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        pkg_dir = tmp_path / "cached-pack"
        layers_dir = pkg_dir / "portrait" / "layers" / "A"
        layers_dir.mkdir(parents=True)
        for name in ("body.webp", "face01.webp", "face02.webp"):
            (layers_dir / name).write_bytes(tiny_webp)

        layers_data = {
            "version": 3,
            "defaultOutfit": "uniform",
            "defaultPose": "a",
            "canvases": {"A": {"width": 1000, "height": 1000}},
            "outfits": {
                "uniform": {"name": "校服", "icon": "🎒"},
                "casual": {"name": "便服", "icon": "👗"},
            },
            "poses": {"a": {"name": "站姿", "canvas": "A"}},
            "faces": {
                "01": {"label": "平常", "emotion": "gentle", "weights": {"gentle": 3}},
                "02": {"label": "微笑", "emotion": "happy", "weights": {"happy": 3}},
            },
            "looks": {
                "a/uniform": {
                    "pose": "a",
                    "outfit": "uniform",
                    "crop": {"left": 0, "top": 0, "width": 500, "height": 800},
                    "faceRect": {"x": 50, "y": 20, "width": 200, "height": 200},
                    "headAnchor": {"x": 150, "y": 20},
                    "body": ["A/body"],
                    "defaultFace": "01",
                    "faces": {
                        "01": {"layers": ["A/face01"], "eyesClosed": False},
                    },
                },
                "a/casual": {
                    "pose": "a",
                    "outfit": "casual",
                    "crop": {"left": 0, "top": 0, "width": 500, "height": 800},
                    "faceRect": {"x": 50, "y": 20, "width": 200, "height": 200},
                    "headAnchor": {"x": 150, "y": 20},
                    "body": ["A/body"],
                    "defaultFace": "02",
                    "faces": {
                        "02": {"layers": ["A/face02"], "eyesClosed": False},
                    },
                },
            },
            "layers": {
                "A/body": {
                    "canvas": "A",
                    "file": "layers/A/body.webp",
                    "rect": {"x": 0, "y": 0, "width": 500, "height": 800},
                    "z": 0,
                    "opacity": 1,
                },
                "A/face01": {
                    "canvas": "A",
                    "file": "layers/A/face01.webp",
                    "rect": {"x": 50, "y": 20, "width": 200, "height": 200},
                    "z": 10,
                    "opacity": 1,
                },
                "A/face02": {
                    "canvas": "A",
                    "file": "layers/A/face02.webp",
                    "rect": {"x": 50, "y": 20, "width": 200, "height": 200},
                    "z": 10,
                    "opacity": 1,
                },
            },
        }
        layers_json = pkg_dir / "portrait" / "layers.json"
        layers_json.write_text(json.dumps(layers_data), encoding="utf-8")

        package = SimpleNamespace(folder=pkg_dir)
        missing_package = SimpleNamespace(folder=tmp_path / "missing-portrait-pack")
        manager = SimpleNamespace(
            get_character=lambda name: (
                package if name == "测试角色" else (missing_package if name == "无立绘角色" else None)
            )
        )
        monkeypatch.setattr(context_builder, "get_character_manager", lambda: manager)

        load_calls = 0
        real_load = context_builder.load_portrait_manifest

        def counting_load(folder):
            nonlocal load_calls
            load_calls += 1
            return real_load(folder)

        monkeypatch.setattr(context_builder, "load_portrait_manifest", counting_load)

        profile = SimpleNamespace(id=1, name="测试角色", system_prompt="你是测试角色。")
        session = SimpleNamespace(user_id="user-1")

        # Missing portrait directory returns None and is not cached.
        no_portrait_profile = SimpleNamespace(id=2, name="无立绘角色", system_prompt="你是无立绘角色。")
        missing_ctx = await _build_ctx(
            temp_db_path, "cache-missing", active_profile=no_portrait_profile, session=session
        )
        assert missing_ctx.menu is None
        assert load_calls == 1
        assert len(context_builder._ACTING_MENU_CACHE) == 0

        # Consecutive context builds for the same character and outfit load manifest once.
        first = await _build_ctx(
            temp_db_path, "cache-s1", active_profile=profile, session=session, outfit="uniform"
        )
        second = await _build_ctx(
            temp_db_path, "cache-s2", active_profile=profile, session=session, outfit="uniform"
        )
        assert load_calls == 2
        assert first.menu["faces"] == ["平常"]
        assert second.menu == first.menu

        # Different outfit has its own cache entry.
        casual_first = await _build_ctx(
            temp_db_path, "cache-s3", active_profile=profile, session=session, outfit="casual"
        )
        casual_second = await _build_ctx(
            temp_db_path, "cache-s4", active_profile=profile, session=session, outfit="casual"
        )
        assert load_calls == 3
        assert casual_first.menu["faces"] == ["微笑"]
        assert casual_second.menu == casual_first.menu

        # Rewriting layers.json invalidates the cached menu and reloads.
        layers_data["faces"]["01"]["label"] = "温柔微笑"
        layers_data["looks"]["a/uniform"]["faces"]["02"] = {"layers": ["A/face02"], "eyesClosed": False}
        layers_json.write_text(json.dumps(layers_data, ensure_ascii=False), encoding="utf-8")

        updated = await _build_ctx(
            temp_db_path, "cache-s5", active_profile=profile, session=session, outfit="uniform"
        )
        assert load_calls == 4
        assert updated.menu["faces"] == ["温柔微笑", "微笑"]
        assert "温柔微笑、微笑" in updated[0].content

        # Deleting the portrait directory stops returning the cached menu.
        shutil.rmtree(pkg_dir / "portrait")
        removed = await _build_ctx(
            temp_db_path, "cache-s6", active_profile=profile, session=session, outfit="uniform"
        )
        assert removed.menu is None

