"""Newly unlocked milestones and triggered story events are reported on the turn's SSE ``done`` event."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.chat_pipelines.context_builder import (
    BuiltContext,
    build_chat_context,
    clear_acting_menu_cache,
    clear_story_event_history,
)
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.stream_persist_policy import build_completion_done_event
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager
from galgame2voice.services.tts_service import TtsService
from tests.helpers.audio import write_test_wav
from tests.helpers.llm_mocks import MockStreamingLLMAdapter

CHAR_NAME = "星野铃"

BEHAVIOR: dict = {
    "version": "1.0",
    "inherit_default_compliments": False,
    "base_turn_points": 1,
    "easter_eggs": [
        {
            "id": "egg_stardust",
            "title": "星尘曲奇的秘密",
            "triggers": ["星尘曲奇"],
            "bonus_delta": 3,
            "emotion": "shy",
            "min_level": 1,
            "reaction_hint": "害羞地承认曲奇是自己偷偷烤的",
        }
    ],
    "milestones": [
        {"id": "ms_hello", "level": 1, "title": "初次招呼"},
        {"id": "ms_lv2_walk", "level": 2, "title": "放学同行"},
        {"id": "ms_lv3_secret", "level": 3, "title": "秘密基地"},
    ],
    "story_events": [
        {
            "id": "ev_star_promise",
            "title": "星空约定",
            "keywords": ["星尘曲奇"],
            "prompt_hint": "约定下次一起去天台看星星。",
            "once": True,
        }
    ],
}


@pytest.fixture(autouse=True)
def _reset_caches():
    clear_behavior_cache()
    clear_acting_menu_cache()
    clear_story_event_history()
    CharacterManager.reset_instance()
    yield
    clear_behavior_cache()
    clear_acting_menu_cache()
    clear_story_event_history()
    CharacterManager.reset_instance()


def _create_pack(chars_dir: Path, behavior: dict) -> Path:
    pack_dir = chars_dir / "hoshino_rin"
    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=4.0, sample_rate=16000)
    manifest = {
        "id": "hoshino_rin",
        "name": CHAR_NAME,
        "aliases": [],
        "default_emotion": "gentle",
        "system_prompt": f"你是{CHAR_NAME}。",
        "emotions": {
            "gentle": {"audio": "refs/gentle.wav", "text": "こんにちは、今日はいい天気ですね。", "lang": "ja"}
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (pack_dir / "behavior.json").write_text(json.dumps(behavior, ensure_ascii=False), encoding="utf-8")
    CharacterManager.get_instance(chars_dir).discover_characters()
    return pack_dir


def _insert_voice_profile(db_path: str, ref_audio: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, "
            "ref_audio_path, prompt_text, prompt_lang, is_default) VALUES (1, ?, 'a.ckpt', 'a.pth', ?, 'テスト', 'ja', 1);",
            (CHAR_NAME, str(ref_audio)),
        )


async def _set_score(db_path: str, user_id: str, character_id: int, score: int) -> None:
    async with get_db(db_path) as conn:
        await crud.update_character_affection(
            conn, user_id=user_id, character_id=character_id, updates=CharacterAffectionUpdate(affection_score=score)
        )


class TestHandleTurnAffectionNewMilestones:
    async def test_custom_milestones_are_reported_once_with_id_title_and_level(self, isolate_test_database):
        cfg = CharacterBehaviorConfig.model_validate(BEHAVIOR)
        svc = AffectionService(db_path=isolate_test_database)
        day = "2026-12-14"

        r0 = await svc.handle_turn_affection(
            user_id="u1", character_id=7, user_text="你好", behavior=cfg, today_date_str=day
        )
        assert r0["new_milestones"] == [{"id": "ms_hello", "title": "初次招呼", "level": 1}]

        r1 = await svc.handle_turn_affection(
            user_id="u1", character_id=7, user_text="再聊聊", behavior=cfg, today_date_str=day
        )
        assert r1["new_milestones"] == []

        # 18 + base 1 + egg bonus 3 = 22 crosses into level 2 on this turn.
        await _set_score(isolate_test_database, "u1", 7, 18)
        r2 = await svc.handle_turn_affection(
            user_id="u1", character_id=7, user_text="给你星尘曲奇", behavior=cfg, today_date_str=day
        )
        assert r2["level"] == 2 and r2["level_up"] is True
        assert r2["easter_egg"] is not None and r2["easter_egg"]["id"] == "egg_stardust"
        # The easter egg id is unlocked too, but only milestones are listed.
        assert r2["new_milestones"] == [{"id": "ms_lv2_walk", "title": "放学同行", "level": 2}]
        assert r2["unlocked_count"] == 3

        r3 = await svc.handle_turn_affection(
            user_id="u1", character_id=7, user_text="给你星尘曲奇", behavior=cfg, today_date_str=day
        )
        assert r3["level_up"] is False
        assert r3["new_milestones"] == []

    async def test_skipped_levels_list_every_newly_reached_milestone(self, isolate_test_database):
        cfg = CharacterBehaviorConfig.model_validate(BEHAVIOR)
        svc = AffectionService(db_path=isolate_test_database)
        await _set_score(isolate_test_database, "u_jump", 7, 45)
        res = await svc.handle_turn_affection(user_id="u_jump", character_id=7, user_text="嗨", behavior=cfg)
        assert [m["id"] for m in res["new_milestones"]] == ["ms_hello", "ms_lv2_walk", "ms_lv3_secret"]
        assert [m["level"] for m in res["new_milestones"]] == [1, 2, 3]

    async def test_legacy_builtin_natsume_milestones(self, isolate_test_database):
        svc = AffectionService(db_path=isolate_test_database)
        r0 = await svc.handle_turn_affection(user_id="u_nat", character_id=1, user_text="你好", character_name=None)
        assert r0["new_milestones"] == [{"id": "milestone_lv1", "title": "初识之缘", "level": 1}]

        r1 = await svc.handle_turn_affection(user_id="u_nat", character_id=1, user_text="你好", character_name=None)
        assert r1["new_milestones"] == []

        await _set_score(isolate_test_database, "u_nat", 1, 19)
        r2 = await svc.handle_turn_affection(user_id="u_nat", character_id=1, user_text="你好", character_name=None)
        assert r2["level_up"] is True
        assert r2["new_milestones"] == [{"id": "milestone_lv2", "title": "同伴日常", "level": 2}]

    def test_fallback_payload_has_empty_new_milestones(self):
        payload = AffectionService.get_fallback_payload("gentle")
        assert payload["new_milestones"] == []


class TestCompletionDoneStoryEvent:
    @staticmethod
    def _done(**overrides):
        kwargs = dict(
            full_chinese="你好",
            full_japanese="こんにちは",
            final_lines=None,
            final_emotion="gentle",
            affection={"emotion": "gentle"},
            metrics={},
            total_audio_url="",
            chunks=[],
            latency_ms=1,
            tts_params=None,
            persisted_message_id=None,
            telemetry={},
            cancel_flagged=False,
            has_meaningful_content=True,
            lines_truncated=False,
        )
        kwargs.update(overrides)
        return build_completion_done_event(**kwargs)

    def test_story_event_included_only_when_given(self):
        baseline = self._done()
        assert "story_event" not in baseline["data"]
        assert self._done(story_event=None) == baseline

        with_event = self._done(story_event={"id": "ev_star_promise", "title": "星空约定"})
        assert with_event["data"]["story_event"] == {"id": "ev_star_promise", "title": "星空约定"}
        assert {k: v for k, v in with_event["data"].items() if k != "story_event"} == baseline["data"]


class TestContextBuilderStoryEventMeta:
    async def _build(self, db_path: str, prompt: str, *, memory: bool = True) -> BuiltContext:
        async with get_db(db_path) as conn:
            return await build_chat_context(
                conn=conn,
                session_id="s_story",
                user_prompt=prompt,
                session_manager=SessionManager(db_path=db_path),
                memory_service=MemoryService(db_path=db_path) if memory else None,
            )

    @pytest.mark.parametrize("memory", [True, False])
    async def test_once_event_is_surfaced_once_then_omitted(self, isolate_test_database, tmp_path, memory):
        pack = _create_pack(tmp_path / "characters", BEHAVIOR)
        _insert_voice_profile(isolate_test_database, pack / "refs" / "gentle.wav")
        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(conn, session_id="s_story", user_id="u_story", voice_profile_id=1)

        plain = await self._build(isolate_test_database, "今天天气不错", memory=memory)
        assert plain.story_event is None

        first = await self._build(isolate_test_database, "我带了星尘曲奇", memory=memory)
        assert first.story_event == {"id": "ev_star_promise", "title": "星空约定"}
        assert "【触发剧情事件】（星空约定）约定下次一起去天台看星星。" in first[0].content
        assert first.pending_once_story_event == ("u_story", 1, "ev_star_promise")
        from galgame2voice.services.chat_pipelines.context_builder import record_story_event_seen
        async with get_db(isolate_test_database) as conn:
            await record_story_event_seen(conn, *first.pending_once_story_event)

        again = await self._build(isolate_test_database, "还有星尘曲奇哦", memory=memory)
        assert again.story_event is None
        assert "【触发剧情事件】" not in again[0].content


class TestStreamCoordinatorStoryEvent:
    @staticmethod
    def _coordinator(db_path: str, **kwargs) -> StreamCoordinator:
        return StreamCoordinator(
            adapter=SimpleNamespace(api_key="synthetic"),
            model_name="m",
            actual_provider_id="custom",
            session_id="s_coord",
            prompt="你好",
            tts_service=SimpleNamespace(),
            db_path=db_path,
            metrics_collector=SimpleNamespace(),
            affection_service=SimpleNamespace(),
            **kwargs,
        )

    def test_story_event_comes_from_built_context_or_explicit_argument(self, isolate_test_database):
        meta = {"id": "ev_star_promise", "title": "星空约定"}
        from_context = self._coordinator(isolate_test_database, messages=BuiltContext([], story_event=meta))
        assert from_context.story_event == meta
        explicit = self._coordinator(isolate_test_database, messages=[], story_event=meta)
        assert explicit.story_event == meta
        assert self._coordinator(isolate_test_database, messages=[]).story_event is None


class TestStreamChatEndToEnd:
    async def test_done_reports_level_up_milestones_easter_egg_and_story_event(
        self, isolate_test_database, tmp_path, mock_gpt_sovits
    ):
        pack = _create_pack(tmp_path / "characters", BEHAVIOR)
        _insert_voice_profile(isolate_test_database, pack / "refs" / "gentle.wav")
        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(conn, session_id="s_e2e", user_id="u_e2e", voice_profile_id=1)
        # 18 + base 1 + egg bonus 3 = 22: the turn levels up into level 2.
        await _set_score(isolate_test_database, "u_e2e", 1, 18)

        audio_dir = tmp_path / "audio"
        audio_dir.mkdir()
        service = ChatService(
            tts_service=TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=audio_dir),
            db_path=isolate_test_database,
        )
        service._extract_memory_safe = AsyncMock()
        reply = json.dumps(
            {"tts": {"emotion": "shy"}, "chinese": "诶？你怎么知道曲奇的事。", "japanese": "えっ？どうしてクッキーのこと知ってるの。"},
            ensure_ascii=False,
        )

        async def _adapter(*args, **kwargs):
            return MockStreamingLLMAdapter(stream_chunks=[reply[i : i + 16] for i in range(0, len(reply), 16)]), "mock"

        service._get_active_llm_adapter = _adapter

        async def _turn(prompt: str) -> dict:
            events = [e async for e in service.stream_chat(prompt=prompt, session_id="s_e2e", character_name=CHAR_NAME)]
            errors = [e for e in events if e["event"] == "error"]
            assert not errors, errors
            return next(e["data"] for e in events if e["event"] == "done")

        try:
            done1 = await _turn("给你带了星尘曲奇")
            assert done1["truncated"] is False
            affection = done1["affection"]
            assert affection["level_up"] is True and affection["level"] == 2
            assert affection["easter_egg"]["id"] == "egg_stardust"
            assert affection["new_milestones"] == [
                {"id": "ms_hello", "title": "初次招呼", "level": 1},
                {"id": "ms_lv2_walk", "title": "放学同行", "level": 2},
            ]
            assert done1["story_event"] == {"id": "ev_star_promise", "title": "星空约定"}

            done2 = await _turn("曲奇好吃吗")
            assert done2["affection"]["level_up"] is False
            assert done2["affection"]["new_milestones"] == []
            assert done2["affection"]["easter_egg"] is None
            assert "story_event" not in done2

            # A once-only event does not fire again even when its keyword comes back.
            done3 = await _turn("再来一块星尘曲奇")
            assert done3["affection"]["easter_egg"]["id"] == "egg_stardust"
            assert done3["affection"]["new_milestones"] == []
            assert "story_event" not in done3
        finally:
            await service.aclose()
