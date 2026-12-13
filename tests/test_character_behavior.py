"""Tests for data-driven Character Behavior Packs (behavior.json schema, loader, cache, and runtime wiring)."""

from __future__ import annotations

from contextlib import closing
import inspect
import json
import logging
from pathlib import Path
import sqlite3
import struct
import wave

from pydantic import ValidationError
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_behavior import (
    MAX_BEHAVIOR_BYTES,
    CharacterBehaviorConfig,
)
from galgame2voice.services import affection_service as affection_module
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR,
    NATSUME_BUILTIN_BEHAVIOR,
    clear_behavior_cache,
    load_character_behavior,
    resolve_character_behavior,
)
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000) -> None:
    """Writes a minimal valid PCM WAV file within the 3-10s reference audio duration window."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * n_frames)


def _create_character_pack(
    chars_dir: Path,
    folder_name: str,
    *,
    char_id: str,
    name: str,
    aliases: list[str] | None = None,
    behavior_payload: dict | str | None = None,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav")
    manifest = {
        "id": char_id,
        "name": name,
        "aliases": aliases or [],
        "default_emotion": "gentle",
        "system_prompt": f"你是{name}。",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは、今日はいい天気ですね。",
                "lang": "ja",
            }
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if behavior_payload is not None:
        raw = behavior_payload if isinstance(behavior_payload, str) else json.dumps(behavior_payload, ensure_ascii=False)
        (pack_dir / "behavior.json").write_text(raw, encoding="utf-8")
    return pack_dir


@pytest.fixture(autouse=True)
def _reset_behavior_and_manager():
    clear_behavior_cache()
    CharacterManager.reset_instance()
    yield
    clear_behavior_cache()
    CharacterManager.reset_instance()


class TestBehaviorSchemaValidation:
    def test_valid_full_behavior_config_parses_and_sorts_stages(self):
        cfg = CharacterBehaviorConfig.model_validate({
            "version": "1.0",
            "inherit_default_compliments": True,
            "base_turn_points": 1,
            "max_turn_points": 12,
            "min_turn_points": -8,
            "positive_keywords": [
                {"id": "cake", "keyword": "草莓蛋糕", "delta": 4, "reason": "favorite_food", "cooldown_turns": 2, "daily_cap": 6},
            ],
            "negative_keywords": [
                {"id": "rude", "keywords": ["闭嘴", "走开"], "delta": -3, "reason": "rude_words", "cooldown_turns": 1},
            ],
            "easter_eggs": [
                {
                    "id": "egg_stardust",
                    "title": "星尘曲奇",
                    "keywords": ["星尘曲奇", "手作曲奇"],
                    "bonus_delta": 3,
                    "emotion": "害羞",
                    "min_level": 1,
                    "reaction_hint": "害羞地承认那是自己偷偷烤的",
                    "unlock_note": "解锁了点心烘焙记忆",
                }
            ],
            "relationship_stages": [
                {"min_score": 40, "title": "挚友", "prompt_guidance": "亲切自在，分享心事"},
                {"min_score": 0, "title": "初见", "prompt_guidance": "保持礼貌和分寸"},
            ],
            "milestones": [
                {"id": "ms_rooftop", "level": 2, "min_score": 25, "title": "天台红茶", "prompt_unlock": "允许主动邀请去天台喝红茶"}
            ],
        })

        assert cfg.positive_keywords[0].keywords == ["草莓蛋糕"]
        assert cfg.easter_eggs[0].emotion == "shy"
        assert [s.min_score for s in cfg.relationship_stages] == [0, 40]
        assert cfg.resolve_stage(10).title == "初见"
        assert cfg.resolve_stage(40).title == "挚友"

    @pytest.mark.parametrize(
        "payload",
        [
            {"positive_keywords": [{"keywords": ["甜点"], "delta": -1}]},
            {"positive_keywords": [{"keywords": ["甜点"], "delta": 99}]},
            {"positive_keywords": [{"keywords": ["甜点"], "delta": True}]},
            {"positive_keywords": [{"keywords": [], "delta": 2}]},
            {"positive_keywords": [{"keywords": ["   "], "delta": 2}]},
            {"negative_keywords": [{"keywords": ["讨厌"], "delta": 2}]},
            {"negative_keywords": [{"keywords": ["讨厌"], "delta": 0}]},
            {"easter_eggs": [{"id": "e1", "triggers": ["a"], "emotion": "nonexistent_emotion"}]},
            {"easter_eggs": [{"id": "dup", "triggers": ["a"]}, {"id": "dup", "triggers": ["b"]}]},
            {"milestones": [{"id": "m1", "level": 1}, {"id": "m1", "level": 2}]},
            {"relationship_stages": [{"min_score": 10, "title": "MissingBase", "prompt_guidance": "x"}]},
            {"relationship_stages": [
                {"min_score": 0, "title": "A", "prompt_guidance": "x"},
                {"min_score": 0, "title": "B", "prompt_guidance": "y"},
            ]},
            {"min_turn_points": 5, "max_turn_points": 2},
        ],
    )
    def test_invalid_behavior_configs_rejected_strictly(self, payload):
        with pytest.raises(ValidationError):
            CharacterBehaviorConfig.model_validate(payload)


class TestBehaviorLoaderAndFallback:
    def test_malformed_json_logs_warning_and_falls_back_safely(self, tmp_path, caplog):
        pack_dir = tmp_path / "natsume_bad"
        pack_dir.mkdir()
        (pack_dir / "behavior.json").write_text("{not valid json", encoding="utf-8")

        with caplog.at_level(logging.WARNING, logger="galgame2voice.services.character_behavior"):
            loaded = load_character_behavior(pack_dir)
            resolved = resolve_character_behavior("四季夏目", pack_dir=pack_dir)

        assert loaded is None
        assert resolved == GENERIC_DEFAULT_BEHAVIOR
        assert any("Invalid behavior.json" in rec.message for rec in caplog.records)

    def test_schema_invalid_and_oversized_behavior_files_fall_back_gracefully(self, tmp_path, caplog):
        bad_schema_dir = tmp_path / "bad_schema"
        bad_schema_dir.mkdir()
        (bad_schema_dir / "behavior.json").write_text(
            json.dumps({"positive_keywords": [{"keywords": ["糖"], "delta": -5}]}),
            encoding="utf-8",
        )
        with caplog.at_level(logging.WARNING, logger="galgame2voice.services.character_behavior"):
            assert load_character_behavior(bad_schema_dir) is None
            assert resolve_character_behavior("爱丽丝", pack_dir=bad_schema_dir) == GENERIC_DEFAULT_BEHAVIOR

        huge_dir = tmp_path / "huge"
        huge_dir.mkdir()
        (huge_dir / "behavior.json").write_text("{" + (" " * (MAX_BEHAVIOR_BYTES + 16)) + "}", encoding="utf-8")
        assert load_character_behavior(huge_dir) is None

    def test_cache_refreshes_when_behavior_file_changes(self, tmp_path):
        pack_dir = tmp_path / "alice"
        pack_dir.mkdir()
        behavior_file = pack_dir / "behavior.json"
        behavior_file.write_text(
            json.dumps({"positive_keywords": [{"keyword": "红茶", "delta": 2}]}),
            encoding="utf-8",
        )
        cfg1 = load_character_behavior(pack_dir)
        assert cfg1 is not None and cfg1.positive_keywords[0].delta == 2

        # Update file size and mtime
        behavior_file.write_text(
            json.dumps({"positive_keywords": [{"keyword": "伯爵红茶", "delta": 5}]}),
            encoding="utf-8",
        )
        cfg2 = load_character_behavior(pack_dir)
        assert cfg2 is not None and cfg2.positive_keywords[0].delta == 5
        assert cfg2.positive_keywords[0].keywords == ["伯爵红茶"]


class TestNatsumeParityAndGenericIsolation:
    def test_affection_service_contains_zero_hardcoded_natsume_lore(self):
        source = inspect.getsource(affection_module)
        for forbidden in ("星光咖啡馆", "枣子姐", "发卡姬", "喜欢夏目", "死神之蝶", "喫茶ステラ", "昂晴"):
            assert forbidden not in source

    @pytest.mark.parametrize("name", ["四季夏目", "Natsume", "四季夏目（Natsume）", None])
    def test_legacy_natsume_resolves_builtin_preset_without_behavior_json(self, name):
        assert resolve_character_behavior(name) == NATSUME_BUILTIN_BEHAVIOR

    @pytest.mark.parametrize("name", ["千早爱音", "芳乃", "爱丽丝", "夏目贵志", "Natsume Rin"])
    def test_generic_characters_have_zero_natsume_leakage(self, name):
        cfg = resolve_character_behavior(name)
        assert cfg == GENERIC_DEFAULT_BEHAVIOR
        assert cfg.positive_keywords == []
        assert cfg.easter_eggs == []
        assert cfg.milestones == []

    def test_natsume_pack_with_custom_behavior_json_overrides_builtin_preset(self, tmp_path):
        pack_dir = _create_character_pack(
            tmp_path,
            "natsume_custom",
            char_id="natsume",
            name="四季夏目",
            behavior_payload={
                "positive_keywords": [{"keyword": "宇治抹茶", "delta": 4, "reason": "custom_tea"}],
                "easter_eggs": [],
                "milestones": [],
            },
        )
        CharacterManager.get_instance(tmp_path).discover_characters()
        svc = AffectionService(":memory:")

        # Builtin Natsume lore no longer fires because custom behavior.json replaced it.
        assert svc.calculate_turn_points("今天去兼职了", character_name="四季夏目") == (
            1, ["base_turn", "base_interaction (+1)"],
        )
        assert svc.check_easter_eggs("女仆装", 5, character_name="四季夏目") is None

        # Custom keyword fires cleanly.
        pts, reasons = svc.calculate_turn_points("我想喝宇治抹茶", character_name="四季夏目")
        assert pts == 1 + 4
        assert "custom_tea" in reasons
        assert resolve_character_behavior("四季夏目", pack_dir=pack_dir).positive_keywords[0].reason == "custom_tea"


class TestCustomBehaviorEndToEnd:
    async def test_custom_keywords_cooldown_daily_cap_negative_easter_eggs_and_milestones(
        self, tmp_path, isolate_test_database
    ):
        _create_character_pack(
            tmp_path,
            "alice",
            char_id="alice",
            name="爱丽丝",
            behavior_payload={
                "version": "1.0",
                "inherit_default_compliments": True,
                "base_turn_points": 1,
                "max_turn_points": 10,
                "min_turn_points": -5,
                "positive_keywords": [
                    {
                        "id": "strawberry_cake",
                        "keywords": ["草莓蛋糕", "草莓塔"],
                        "delta": 4,
                        "reason": "sweet_tooth",
                        "cooldown_turns": 2,
                        "daily_cap": 6,
                    }
                ],
                "negative_keywords": [
                    {
                        "id": "rude",
                        "keywords": ["烦死了", "闭嘴"],
                        "delta": -3,
                        "reason": "rude_words",
                    }
                ],
                "easter_eggs": [
                    {
                        "id": "egg_stardust",
                        "title": "星尘曲奇的秘密",
                        "triggers": ["星尘曲奇"],
                        "bonus_delta": 3,
                        "one_time_bonus": True,
                        "emotion": "shy",
                        "min_level": 1,
                        "reaction_hint": "害羞地承认曲奇是自己偷偷烤的",
                        "unlock_note": "已解锁烘焙小秘密",
                    }
                ],
                "relationship_stages": [
                    {"min_score": 0, "title": "陌生同学", "prompt_guidance": "保持礼貌距离，语气克制"},
                    {"min_score": 12, "title": "放学同行", "prompt_guidance": "轻松亲近，像熟悉的同桌一样聊天"},
                ],
                "milestones": [
                    {
                        "id": "ms_rooftop_tea",
                        "level": 1,
                        "min_score": 10,
                        "title": "天台红茶",
                        "prompt_unlock": "现在可以主动邀请玩家去天台喝红茶",
                    }
                ],
            },
        )
        CharacterManager.get_instance(tmp_path).discover_characters()
        svc = AffectionService(db_path=isolate_test_database)
        day = "2026-12-13"

        # Turn 0: base (+1) + strawberry_cake (+4) + egg_stardust bonus (+3) = +8
        r0 = await svc.handle_turn_affection(
            user_id="u_alice", character_id=2, user_text="带了草莓蛋糕和星尘曲奇给你！",
            character_name="爱丽丝", daily_limit=30, today_date_str=day,
        )
        assert r0["score"] == 8
        assert r0["points_earned"] == 8
        assert r0["emotion"] == "shy"
        assert r0["level_name"] == "陌生同学"
        assert r0["easter_egg"] is not None and r0["easter_egg"]["id"] == "egg_stardust"
        assert r0["easter_egg"]["reaction_hint"] == "害羞地承认曲奇是自己偷偷烤的"
        assert "sweet_tooth" in r0["reasons"]
        assert "easter_egg_bonus" in r0["reasons"]
        assert r0["unlocked_count"] == 1

        # Turn 1: strawberry_cake is on cooldown (diff=1 <= 2), one_time_bonus egg gives no repeat bonus -> base (+1) only
        r1 = await svc.handle_turn_affection(
            user_id="u_alice", character_id=2, user_text="再来一块草莓蛋糕和星尘曲奇",
            character_name="爱丽丝", daily_limit=30, today_date_str=day,
        )
        assert r1["score"] == 9
        assert r1["points_earned"] == 1
        assert "sweet_tooth" not in r1["reasons"]
        assert "easter_egg_bonus" not in r1["reasons"]

        # Turn 2: strawberry_cake still on cooldown (diff=2 <= 2) -> base (+1) -> score 10 unlocks ms_rooftop_tea!
        r2 = await svc.handle_turn_affection(
            user_id="u_alice", character_id=2, user_text="草莓蛋糕真香",
            character_name="爱丽丝", daily_limit=30, today_date_str=day,
        )
        assert r2["score"] == 10
        assert r2["unlocked_count"] == 2
        async with get_db(isolate_test_database) as conn:
            aff = await crud.get_character_affection(conn, user_id="u_alice", character_id=2)
            assert set(aff.unlocked_dialogues) == {"egg_stardust", "ms_rooftop_tea"}

        # Turn 3: cooldown cleared (diff=3 > 2), daily_cap=6 has only 2 left (6-4=2) -> base (+1) + sweet_tooth (+2) = +3 -> score 13!
        r3 = await svc.handle_turn_affection(
            user_id="u_alice", character_id=2, user_text="草莓蛋糕！",
            character_name="爱丽丝", daily_limit=30, today_date_str=day,
        )
        assert r3["score"] == 13
        assert r3["points_earned"] == 3
        assert r3["level_name"] == "放学同行"

        # Turn 4: negative keyword drops score (base +1 - 3 = -2 -> 11) and does NOT alter daily_points_earned
        r4 = await svc.handle_turn_affection(
            user_id="u_alice", character_id=2, user_text="烦死了，闭嘴",
            character_name="爱丽丝", daily_limit=30, today_date_str=day,
        )
        assert r4["score"] == 11
        assert r4["points_earned"] == -2
        assert r4["daily_points_earned"] == 13
        assert "rude_words" in r4["reasons"]

        # Turn 5: negated negative keyword ("并不烦死了" -> wait: "不觉得烦死了") earns base +1, not penalty
        r5 = await svc.handle_turn_affection(
            user_id="u_alice", character_id=2, user_text="其实一点也不烦死了",
            character_name="爱丽丝", daily_limit=30, today_date_str=day,
        )
        assert r5["score"] == 12
        assert r5["points_earned"] == 1
        assert r5["level_name"] == "放学同行"

        # Verify context_builder injects custom stage guidance, unlocked milestone, and active easter egg hint
        with closing(sqlite3.connect(isolate_test_database)) as raw_conn, raw_conn:
            raw_conn.execute(
                "INSERT OR IGNORE INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, is_default) "
                "VALUES (2, '爱丽丝', 'a.ckpt', 'a.pth', 'a.wav', 'テスト', 0);"
            )
        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(conn, session_id="sess_alice", user_id="u_alice", voice_profile_id=2)
            messages = await build_chat_context(
                conn=conn,
                session_id="sess_alice",
                user_prompt="你还记得星尘曲奇吗？",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=MemoryService(db_path=isolate_test_database),
            )
        sys_prompt = messages[0].content
        assert "Lv.1 (放学同行)" in sys_prompt
        assert "轻松亲近，像熟悉的同桌一样聊天" in sys_prompt
        assert "已解锁关系里程碑：（天台红茶）现在可以主动邀请玩家去天台喝红茶" in sys_prompt
        assert "特殊互动彩蛋提示：（星尘曲奇的秘密）害羞地承认曲奇是自己偷偷烤的；已解锁烘焙小秘密" in sys_prompt

    async def test_inherit_default_compliments_false_and_negative_score_floor(self, tmp_path, isolate_test_database):
        pack_dir = tmp_path / "strict_char"
        pack_dir.mkdir()
        (pack_dir / "behavior.json").write_text(
            json.dumps({
                "inherit_default_compliments": False,
                "base_turn_points": 1,
                "negative_keywords": [{"keyword": "讨厌", "delta": -5, "reason": "harsh"}],
            }),
            encoding="utf-8",
        )
        svc = AffectionService(db_path=isolate_test_database)

        # Universal compliment does NOT award +2 when inherit_default_compliments is False
        pts, reasons = svc.calculate_turn_points("你真可爱又温柔", character_name="冷面角色", pack_dir=pack_dir)
        assert pts == 1
        assert "compliment" not in reasons

        # Score floor clamps safely at 0
        async with get_db(isolate_test_database) as conn:
            await crud.update_character_affection(
                conn, user_id="u_floor", character_id=9, updates=CharacterAffectionUpdate(affection_score=2)
            )
        res = await svc.handle_turn_affection(
            user_id="u_floor", character_id=9, user_text="真讨厌",
            character_name="冷面角色", pack_dir=pack_dir,
        )
        assert res["score"] == 0
        assert res["points_earned"] == -2

    async def test_lookalike_custom_voice_does_not_inherit_package_behavior_in_context(
        self, tmp_path, isolate_test_database
    ):
        _create_character_pack(
            tmp_path,
            "alice_pkg",
            char_id="alice_pkg",
            name="爱丽丝",
            aliases=["小爱"],
            behavior_payload={
                "relationship_stages": [
                    {"min_score": 0, "title": "专属阶段", "prompt_guidance": "来自角色包的专属阶段提示"},
                ],
                "milestones": [
                    {"id": "ms_pkg", "level": 1, "title": "专属里程碑", "prompt_unlock": "角色包专属解锁说明"},
                ],
            },
        )
        CharacterManager.get_instance(tmp_path).discover_characters()

        with closing(sqlite3.connect(isolate_test_database)) as raw_conn, raw_conn:
            raw_conn.execute(
                "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, is_default) "
                "VALUES (10, '爱丽丝', 'a.ckpt', 'a.pth', 'a.wav', 'テスト', 1);"
            )
            raw_conn.execute(
                "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, is_default) "
                "VALUES (11, '小爱', 'b.ckpt', 'b.pth', 'b.wav', 'テスト', 0);"
            )
        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(conn, session_id="sess_lookalike", user_id="u_look", voice_profile_id=11)
            messages = await build_chat_context(
                conn=conn,
                session_id="sess_lookalike",
                user_prompt="你好",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=MemoryService(db_path=isolate_test_database),
            )
        sys_prompt = messages[0].content
        assert "专属阶段" not in sys_prompt
        assert "来自角色包的专属阶段提示" not in sys_prompt
        assert "角色包专属解锁说明" not in sys_prompt
        assert "阶段一（0-19分【初识相识】）" in sys_prompt

    async def test_cooldown_does_not_freeze_when_interaction_count_decreases_after_db_restore(
        self, tmp_path, isolate_test_database
    ):
        pack_dir = tmp_path / "restore_char"
        pack_dir.mkdir()
        (pack_dir / "behavior.json").write_text(
            json.dumps({
                "positive_keywords": [
                    {"id": "tea", "keyword": "红茶", "delta": 3, "reason": "tea_topic", "cooldown_turns": 2}
                ],
            }),
            encoding="utf-8",
        )
        svc = AffectionService(db_path=isolate_test_database)

        # Simulate high interaction_count before a DB restore
        async with get_db(isolate_test_database) as conn:
            await crud.update_character_affection(
                conn, user_id="u_restore", character_id=5,
                updates=CharacterAffectionUpdate(interaction_count=20),
            )
        r1 = await svc.handle_turn_affection(
            user_id="u_restore", character_id=5, user_text="来杯红茶吧",
            character_name="测试角色", pack_dir=pack_dir,
        )
        assert r1["points_earned"] == 4
        assert "tea_topic" in r1["reasons"]

        # Simulate DB restore lowering interaction_count from 21 down to 2
        async with get_db(isolate_test_database) as conn:
            await crud.update_character_affection(
                conn, user_id="u_restore", character_id=5,
                updates=CharacterAffectionUpdate(interaction_count=2),
            )
        r2 = await svc.handle_turn_affection(
            user_id="u_restore", character_id=5, user_text="再来杯红茶吧",
            character_name="测试角色", pack_dir=pack_dir,
        )
        assert r2["points_earned"] == 4
        assert "tea_topic" in r2["reasons"]
