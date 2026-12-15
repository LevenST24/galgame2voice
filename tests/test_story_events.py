"""Tests for declarative Story Events in behavior.json (schema, matcher, and context_builder injection)."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import struct
import wave

from pydantic import ValidationError
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig, StoryEventRule
from galgame2voice.services.character_behavior import (
    clear_behavior_cache,
    select_triggered_story_event,
    validate_behavior_file,
)
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.chat_pipelines.context_builder import (
    build_chat_context,
    clear_acting_menu_cache,
    clear_story_event_history,
)
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * n_frames)


def _create_story_pack(
    chars_dir: Path,
    folder_name: str,
    *,
    char_id: str,
    name: str,
    story_events: list[dict],
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav")
    manifest = {
        "id": char_id,
        "name": name,
        "aliases": [],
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
    behavior = {"version": "1.0", "story_events": story_events}
    (pack_dir / "behavior.json").write_text(json.dumps(behavior, ensure_ascii=False), encoding="utf-8")
    return pack_dir


@pytest.fixture(autouse=True)
def _reset_story_caches():
    clear_behavior_cache()
    clear_acting_menu_cache()
    clear_story_event_history()
    CharacterManager.reset_instance()
    yield
    clear_behavior_cache()
    clear_acting_menu_cache()
    clear_story_event_history()
    CharacterManager.reset_instance()


class TestStoryEventSchemaValidation:
    def test_valid_story_events_and_defaults_parse_cleanly(self):
        cfg = CharacterBehaviorConfig.model_validate(
            {
                "version": "1.0",
                "story_events": [
                    {
                        "id": "first_meeting_tea",
                        "title": "初遇红茶",
                        "prompt_hint": "主动端上一杯刚泡好的伯爵红茶。",
                    },
                    {
                        "id": "rooftop_confession",
                        "title": "天台黄昏",
                        "min_level": 3,
                        "max_level": 5,
                        "keyword": "晚霞",
                        "scene": "cafe/rooftop_evening",
                        "prompt_hint": "看着染红的天空，轻声吐露心底藏了很久的话。",
                        "once": False,
                    },
                ],
            }
        )
        assert len(cfg.story_events) == 2
        ev0, ev1 = cfg.story_events
        assert (ev0.min_level, ev0.max_level, ev0.keywords, ev0.scene, ev0.once) == (1, None, [], None, True)
        assert (ev1.min_level, ev1.max_level, ev1.keywords, ev1.scene, ev1.once) == (
            3,
            5,
            ["晚霞"],
            "cafe/rooftop_evening",
            False,
        )

    @pytest.mark.parametrize(
        "payload",
        [
            {"story_events": [{"id": "   ", "title": "A", "prompt_hint": "hint"}]},
            {"story_events": [{"id": "e1", "title": "  ", "prompt_hint": "hint"}]},
            {"story_events": [{"id": "e1", "title": "A", "prompt_hint": "   "}]},
            {"story_events": [{"id": "e1", "title": "A", "prompt_hint": "x" * 301}]},
            {"story_events": [{"id": "e1", "title": "A", "min_level": 0, "prompt_hint": "h"}]},
            {"story_events": [{"id": "e1", "title": "A", "min_level": 6, "prompt_hint": "h"}]},
            {"story_events": [{"id": "e1", "title": "A", "min_level": 4, "max_level": 2, "prompt_hint": "h"}]},
            {"story_events": [{"id": "e1", "title": "A", "min_level": True, "prompt_hint": "h"}]},
            {"story_events": [{"id": "e1", "title": "A", "max_level": False, "prompt_hint": "h"}]},
            {"story_events": [{"id": "e1", "title": "A", "keywords": ["  "], "prompt_hint": "h"}]},
            {
                "story_events": [
                    {"id": "dup_ev", "title": "A", "prompt_hint": "h1"},
                    {"id": "dup_ev", "title": "B", "prompt_hint": "h2"},
                ]
            },
            {
                "story_events": [
                    {"id": f"ev_{i}", "title": f"T{i}", "prompt_hint": "h"} for i in range(33)
                ]
            },
        ],
    )
    def test_invalid_story_events_rejected_strictly(self, payload):
        with pytest.raises(ValidationError):
            CharacterBehaviorConfig.model_validate(payload)

    def test_behavior_guide_example_json_validates_with_story_events(self):
        guide = Path(__file__).resolve().parent.parent / "docs" / "guides" / "character-behavior-pack.md"
        text = guide.read_text(encoding="utf-8")
        match = re.search(r"```json\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
        assert match is not None, "Expected JSON example in character-behavior-pack.md"
        cfg = CharacterBehaviorConfig.model_validate(json.loads(match.group(1)))
        assert len(cfg.story_events) >= 1

    def test_validate_behavior_file_checks_story_events(self, tmp_path):
        good_dir = tmp_path / "good"
        good_dir.mkdir()
        (good_dir / "behavior.json").write_text(
            json.dumps(
                {
                    "story_events": [
                        {"id": "ev_ok", "title": "雨中屋檐", "min_level": 2, "prompt_hint": "递出一把伞。"}
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cfg, path, err = validate_behavior_file(good_dir)
        assert err is None and cfg is not None and path is not None and len(cfg.story_events) == 1

        bad_dir = tmp_path / "bad"
        bad_dir.mkdir()
        (bad_dir / "behavior.json").write_text(
            json.dumps(
                {"story_events": [{"id": "ev_bad", "title": "错级", "min_level": 4, "max_level": 2, "prompt_hint": "x"}]}
            ),
            encoding="utf-8",
        )
        cfg2, _path2, err2 = validate_behavior_file(bad_dir)
        assert cfg2 is None and err2 is not None and "校验失败" in err2


class TestSelectTriggeredStoryEvent:
    def test_matches_level_keywords_scene_and_once_caps_to_one(self):
        cfg = CharacterBehaviorConfig(
            story_events=[
                StoryEventRule(
                    id="ev_rooftop_lv3",
                    title="天台约定",
                    min_level=3,
                    max_level=4,
                    keywords=["晚霞", "Sunset"],
                    scene="rooftop_evening",
                    prompt_hint="提到天台上的晚霞。",
                    once=True,
                ),
                StoryEventRule(
                    id="ev_fallback_any",
                    title="温柔日常",
                    min_level=1,
                    keywords=["晚霞"],
                    prompt_hint="微笑着聊起今天的天气。",
                    once=False,
                ),
            ]
        )

        # Level too low for first rule -> falls through to second matching rule
        hit_lv2 = select_triggered_story_event(
            cfg, level=2, user_message="今天晚霞好美", scene_id="cafe/rooftop_evening"
        )
        assert hit_lv2 is not None and hit_lv2.id == "ev_fallback_any"

        # Level 3 + matching short scene suffix + case-insensitive English keyword -> first rule wins (capped to 1)
        hit_lv3 = select_triggered_story_event(
            cfg, level=3, user_message="Look at the sunset!", scene_id="cafe/rooftop_evening"
        )
        assert hit_lv3 is not None and hit_lv3.id == "ev_rooftop_lv3"

        # Level 5 exceeds max_level=4 -> skips first rule
        hit_lv5 = select_triggered_story_event(
            cfg, level=5, user_message="看晚霞", scene_id="cafe/rooftop_evening"
        )
        assert hit_lv5 is not None and hit_lv5.id == "ev_fallback_any"

        # Wrong or missing scene skips scene-gated rule
        hit_no_scene = select_triggered_story_event(cfg, level=3, user_message="看晚霞", scene_id=None)
        assert hit_no_scene is not None and hit_no_scene.id == "ev_fallback_any"

        # Once rule skipped when already in seen_event_ids; repeatable rule still triggers when seen
        hit_seen = select_triggered_story_event(
            cfg,
            level=3,
            user_message="看晚霞",
            scene_id="cafe/rooftop_evening",
            seen_event_ids=("ev_rooftop_lv3", "ev_fallback_any"),
        )
        assert hit_seen is not None and hit_seen.id == "ev_fallback_any"

        # Non-matching keyword returns None
        assert select_triggered_story_event(cfg, level=3, user_message="今天吃了拉面", scene_id="cafe/rooftop_evening") is None
        assert select_triggered_story_event(None, level=3, user_message="看晚霞") is None


class TestContextBuilderStoryEventInjection:
    async def test_context_builder_injects_single_line_tracks_once_per_owner_and_resolves_scene(
        self, isolate_test_database, tmp_path
    ):
        chars_dir = tmp_path / "characters"
        _create_story_pack(
            chars_dir,
            "shiori_story",
            char_id="shiori",
            name="澄川栞",
            story_events=[
                {
                    "id": "ev_seaside_once",
                    "title": "海风旧书签",
                    "min_level": 2,
                    "keywords": ["晚霞"],
                    "scene": "seaside_sunset",
                    "prompt_hint": "从诗集里抽出押花书签\n递到对方眼前。",
                    "once": True,
                },
                {
                    "id": "ev_seaside_repeat",
                    "title": "潮声回响",
                    "min_level": 2,
                    "keywords": ["晚霞"],
                    "scene": "seaside_sunset",
                    "prompt_hint": "听着海浪声轻声哼起旧歌。",
                    "once": False,
                },
            ],
        )
        CharacterManager.get_instance(chars_dir).discover_characters()

        with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
            conn.execute(
                "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, "
                "ref_audio_path, prompt_text, is_default) VALUES (1, '澄川栞', 'a.ckpt', 'a.pth', 'a.wav', 'テスト', 1);"
            )
        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(
                conn,
                session_id="s_u1",
                user_id="user_a",
                voice_profile_id=1,
                settings_json=json.dumps({"advBackground": "shiori/seaside_sunset"}),
            )
            await crud.upsert_session(
                conn,
                session_id="s_u2",
                user_id="user_b",
                voice_profile_id=1,
                settings_json=json.dumps({"advBackground": "shiori/seaside_sunset"}),
            )
            await crud.upsert_session(
                conn,
                session_id="s_plain_sky",
                user_id="user_b",
                voice_profile_id=1,
                settings_json=json.dumps({"advBackground": "none"}),
            )
            for uid in ("user_a", "user_b"):
                await crud.update_character_affection(
                    conn,
                    user_id=uid,
                    character_id=1,
                    updates=CharacterAffectionUpdate(affection_score=25),
                )

            # Turn 1 for user_a: triggers ev_seaside_once (single line, sanitized newline, capped at 1)
            ctx1 = await build_chat_context(
                conn=conn,
                session_id="s_u1",
                user_prompt="今晚的晚霞好漂亮",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=MemoryService(db_path=isolate_test_database),
            )
            sys1 = ctx1[0].content
            story_lines_1 = [line for line in sys1.splitlines() if line.startswith("【触发剧情事件】")]
            assert len(story_lines_1) == 1
            assert story_lines_1[0] == "【触发剧情事件】（海风旧书签）从诗集里抽出押花书签 递到对方眼前。"
            assert ctx1.pending_once_story_event == ("user_a", 1, "ev_seaside_once")
            from galgame2voice.services.chat_pipelines.context_builder import record_story_event_seen
            await record_story_event_seen(conn, *ctx1.pending_once_story_event)

            # Turn 2 for user_a: ev_seaside_once is already seen -> falls through to repeatable ev_seaside_repeat
            ctx2 = await build_chat_context(
                conn=conn,
                session_id="s_u1",
                user_prompt="再看看晚霞吧",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=MemoryService(db_path=isolate_test_database),
            )
            story_lines_2 = [line for line in ctx2[0].content.splitlines() if line.startswith("【触发剧情事件】")]
            assert len(story_lines_2) == 1
            assert "潮声回响" in story_lines_2[0] and "海风旧书签" not in ctx2[0].content

            # Plain sky ("advBackground": "none") does NOT trigger scene-gated events for user_b
            ctx_none = await build_chat_context(
                conn=conn,
                session_id="s_plain_sky",
                user_prompt="今晚的晚霞好漂亮",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=MemoryService(db_path=isolate_test_database),
            )
            assert "【触发剧情事件】" not in ctx_none[0].content

            # Separate user_b in seaside scene still gets ev_seaside_once (works even with memory_service=None)
            ctx_u2 = await build_chat_context(
                conn=conn,
                session_id="s_u2",
                user_prompt="晚霞真美",
                session_manager=SessionManager(db_path=isolate_test_database),
                memory_service=None,
            )
            story_lines_u2 = [line for line in ctx_u2[0].content.splitlines() if line.startswith("【触发剧情事件】")]
            assert len(story_lines_u2) == 1
            assert "海风旧书签" in story_lines_u2[0]
