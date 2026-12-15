"""Regression tests for PR-A audit fixes (P1-1, P1-2, P1-5, P1-6, P2-4, P2-6, P3-4)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, LLMResponse, TestResult
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import ImportedLine, set_chat_service
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.character_behavior import (
    CharacterBehaviorConfig,
    StoryEventRule,
)
from galgame2voice.services.chat_backup import restore_companion_backup
from galgame2voice.services.chat_pipelines.context_builder import (
    build_chat_context,
    clear_story_event_history,
    record_story_event_seen,
)
from galgame2voice.services.chat_pipelines.stream_affection import TurnAffectionSettler
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


class _NullLLMAdapter(BaseLLMAdapter):
    async def test_connection(self) -> TestResult:
        return TestResult(ok=True, latency_ms=1.0, model_name="mock")

    async def list_models(self) -> list[str]:
        return ["mock"]

    async def chat(self, messages: list[ChatMessage], **kwargs) -> LLMResponse:
        return LLMResponse(content="", model="mock")

    async def stream_chat(self, messages: list[ChatMessage], **kwargs):
        if False:
            yield ""


@pytest.mark.asyncio
async def test_p1_6_unbound_session_and_lookalike_do_not_leak_natsume_affection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "p1_6.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        await crud.upsert_session(conn, session_id="s_unbound", title="通用会话")
        ctx_unbound = await build_chat_context(
            conn,
            "s_unbound",
            "我要喝咖啡，我是你的主人",
            SessionManager(db_path=str(db_path)),
            MemoryService(db_path=str(db_path)),
        )
        assert ctx_unbound.behavior_config is not None
        assert ctx_unbound.behavior_config.positive_keywords == []
        assert ctx_unbound.behavior_config.easter_eggs == []
        assert ctx_unbound.behavior_config.milestones == []

    aff_svc = AffectionService(db_path=str(db_path))
    settler = TurnAffectionSettler(
        affection_service=aff_svc,
        user_id="default_user",
        character_id=0,
        user_text="我要喝咖啡，我是你的主人",
        character_name="Character",
        behavior_config=ctx_unbound.behavior_config,
    )
    res, _ = await settler.settle("好的", "gentle")
    assert res["easter_egg"] is None
    assert res["new_milestones"] == []


@pytest.mark.asyncio
async def test_p1_2_once_story_event_not_burned_before_commit_and_persists_in_db(
    tmp_path: Path,
) -> None:
    clear_story_event_history()
    db_path = tmp_path / "p1_2.db"
    await init_db(db_path)

    cfg = CharacterBehaviorConfig(
        story_events=[
            StoryEventRule(
                id="ev_once_tea",
                title="天台茶会",
                min_level=1,
                keywords=["茶会"],
                prompt_hint="邀请对方去天台喝茶",
                once=True,
            )
        ]
    )

    from unittest.mock import patch

    with patch(
        "galgame2voice.services.chat_pipelines.context_builder.resolve_character_behavior",
        return_value=cfg,
    ):
        async with get_db(db_path) as conn:
            await crud.upsert_session(conn, session_id="s_story", title="剧情会话")
            # Turn 1: build_chat_context selects event, but turn is NOT committed -> must NOT burn!
            ctx1 = await build_chat_context(
                conn,
                "s_story",
                "去天台开茶会吧",
                SessionManager(db_path=str(db_path)),
                None,
                character_name="测试角色",
            )
            assert ctx1.story_event is not None and ctx1.story_event["id"] == "ev_once_tea"
            assert ctx1.pending_once_story_event == ("default_user", 0, "ev_once_tea")

            # Turn 2: since Turn 1 failed before commit, ev_once_tea MUST still be eligible!
            ctx2 = await build_chat_context(
                conn,
                "s_story",
                "再去天台开茶会吧",
                SessionManager(db_path=str(db_path)),
                None,
                character_name="测试角色",
            )
            assert ctx2.story_event is not None and ctx2.story_event["id"] == "ev_once_tea"

            # Now simulate Turn 2 committed -> record_story_event_seen persists to SQLite
            await record_story_event_seen(conn, "default_user", 0, "ev_once_tea")
            # Clear in-memory cache (simulating process restart!)
            clear_story_event_history()

            # Turn 3: persisted DB record must still block ev_once_tea!
            ctx3 = await build_chat_context(
                conn,
                "s_story",
                "第三次提茶会",
                SessionManager(db_path=str(db_path)),
                None,
                character_name="测试角色",
            )
            assert ctx3.story_event is None


@pytest.mark.asyncio
async def test_p2_6_auto_background_reads_recent_act_scene_for_story_events(
    tmp_path: Path,
) -> None:
    clear_story_event_history()
    db_path = tmp_path / "p2_6.db"
    await init_db(db_path)

    cfg = CharacterBehaviorConfig(
        story_events=[
            StoryEventRule(
                id="ev_shrine_only",
                title="神社参拜",
                min_level=1,
                scene="shrine",
                prompt_hint="在神社祈福",
                once=False,
            )
        ]
    )
    from unittest.mock import patch

    with patch(
        "galgame2voice.services.chat_pipelines.context_builder.resolve_character_behavior",
        return_value=cfg,
    ), patch(
        "galgame2voice.services.chat_pipelines.context_builder._load_available_scenes",
        return_value=["classroom", "shrine"],
    ), patch(
        "galgame2voice.services.chat_pipelines.context_builder.attach_scenes_to_menu",
        side_effect=lambda menu, scenes: {**(menu or {}), "scenes": scenes},
    ):
        async with get_db(db_path) as conn:
            await crud.upsert_session(
                conn,
                session_id="s_scene",
                title="自动背景",
                settings_json=json.dumps({"advBackground": ""}),
            )
            await crud.add_message(
                conn,
                MessageCreate(
                    session_id="s_scene",
                    role="assistant",
                    content_chinese="我们到神社啦。",
                    lines_json=json.dumps(
                        [
                            {
                                "index": 0,
                                "zh": "我们到神社啦。",
                                "ja": "神社に着いたよ。",
                                "emotion": "happy",
                                "act": {"scene": "shrine"},
                                "audio": {"status": "skipped", "chunks": []},
                            }
                        ],
                        ensure_ascii=False,
                    ),
                ),
            )
            ctx = await build_chat_context(
                conn,
                "s_scene",
                "你好",
                SessionManager(db_path=str(db_path)),
                None,
                character_name="测试角色",
            )
            assert ctx.story_event is not None
            assert ctx.story_event["id"] == "ev_shrine_only"


def test_p1_5_imported_line_preserves_valid_act_scene() -> None:
    line = ImportedLine(
        index=0,
        zh="来到天台。",
        ja="屋上に来たよ。",
        act={"scene": "rooftop_evening", "face": "smile", "bad_key": "x"},
    )
    assert line.act == {"scene": "rooftop_evening", "face": "smile"}


@pytest.mark.asyncio
async def test_p3_4_companion_restore_merges_unlocked_and_nickname_on_equal_score(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "p3_4.db"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        prof = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="测试角色",
                ref_audio_path="chars/test/ref.wav",
                ref_text="hello",
                gpt_weights_path="chars/test/gpt.ckpt",
                sovits_weights_path="chars/test/sovits.pth",
            ),
        )
        await crud.get_or_create_character_affection(conn, user_id="default_user", character_id=prof.id)
        await crud.update_character_affection(
            conn,
            user_id="default_user",
            character_id=prof.id,
            updates=CharacterAffectionUpdate(
                affection_score=20,
                affection_level=2,
                interaction_count=5,
                unlocked_dialogues=["ms_a"],
            ),
        )
        await restore_companion_backup(
            conn,
            {
                "memories": [
                    {
                        "user_id": "default_user",
                        "character_name": "测试角色",
                        "category": "identity",
                        "fact_key": "nickname",
                        "fact_value": "阿哲",
                        "confidence": 1.0,
                        "updated_at": "2026-12-15T12:00:00Z",
                    }
                ],
                "affection": [
                    {
                        "user_id": "default_user",
                        "character_name": "测试角色",
                        "score": 20,
                        "level": 2,
                        "interaction_count": 5,
                        "unlocked_dialogues": ["ms_b"],
                    }
                ],
            },
        )
        updated = await crud.get_character_affection(conn, user_id="default_user", character_id=prof.id)
        assert updated is not None
        assert set(updated.unlocked_dialogues) == {"ms_a", "ms_b"}
        assert updated.custom_nickname == "阿哲"


@pytest.mark.asyncio
async def test_p1_1_http_sse_forwards_done_frame_when_interrupted_by_voice_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from galgame2voice.services.chat_pipelines.turn_ownership import serialize_stream_turn

    db_path = tmp_path / "p1_1.db"
    await init_db(db_path)

    class _FakeSvc:
        def __init__(self, db: str) -> None:
            self.db_path = db

        @serialize_stream_turn
        async def stream_chat(
            self,
            prompt,
            session_id="default",
            cancel_event=None,
            interrupt_voice_tail: bool = False,
            _on_voice_tail=None,
            **kwargs,
        ):
            if prompt == "turn1":
                _on_voice_tail()
                yield {"event": "text", "data": {"type": "text", "content": "hi"}}
                # Wait until interrupt_voice_tail sets turn_cancel_event
                await asyncio.wait_for(cancel_event.wait(), timeout=2.0)
                yield {"event": "done", "data": {"type": "done", "message_id": 101, "truncated": False}}
            else:
                yield {"event": "done", "data": {"type": "done", "message_id": 102, "truncated": False}}

    app = create_app()
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    fake_svc = _FakeSvc(str(db_path))
    set_chat_service(fake_svc)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            async def _read_turn1() -> str:
                async with client.stream(
                    "POST",
                    "/api/chat/stream",
                    json={"prompt": "turn1", "session_id": "s_sse"},
                ) as resp:
                    chunks = []
                    async for text in resp.aiter_text():
                        chunks.append(text)
                    return "".join(chunks)

            t1 = asyncio.create_task(_read_turn1())
            await asyncio.sleep(0.05)
            r2_task = asyncio.create_task(
                client.post(
                    "/api/chat/stream",
                    json={"prompt": "turn2", "session_id": "s_sse", "interrupt_voice_tail": True},
                )
            )
            body1 = await asyncio.wait_for(t1, timeout=3.0)
            r2 = await asyncio.wait_for(r2_task, timeout=3.0)
            assert r2.status_code == 200
            assert "event: done" in body1
            assert '"message_id": 101' in body1
    finally:
        set_chat_service(None)
