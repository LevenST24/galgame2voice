"""Tests for the built-in text-only character Sumikawa Shiori (builtin_shiori)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, TestResult
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, MessageCreate, UserMemoryCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.builtin_characters import (
    BUILTIN_SHIORI_ID,
    BUILTIN_SHIORI_NAME,
    BUILTIN_SHIORI_WORK,
    ensure_builtin_characters,
    get_builtin_portrait,
)
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.tts_service import TtsService
from tests.helpers.audio import write_test_wav

BASE_URL = "http://127.0.0.1:8080"


class _FakeLinesLLM(BaseLLMAdapter):
    """Minimal stand-in LLM returning bilingual lines JSON."""

    def __init__(self, reply_text: str) -> None:
        super().__init__(api_key="test-key", base_url="http://127.0.0.1:1")
        self.reply_text = reply_text
        self.received_messages: list[ChatMessage] = []

    async def stream_chat(self, messages: list[ChatMessage], model: str, temperature: float = 1.0, **kwargs):
        self.received_messages = list(messages)
        yield self.reply_text

    async def test_connection(self, model: str | None = None) -> TestResult:
        return TestResult(success=True, message="ok")

    async def list_models(self) -> list[str]:
        return ["fake-model"]


def _install_user_pack(chars_dir: Path, char_id: str = "alice", name: str = "爱丽丝") -> Path:
    pack_dir = chars_dir / char_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=4.0)
    (pack_dir / "gpt.ckpt").write_bytes(b"g" * 1024)
    (pack_dir / "sovits.pth").write_bytes(b"s" * 1024)
    manifest = {
        "id": char_id,
        "name": name,
        "default_emotion": "gentle",
        "system_prompt": f"你是{name}。",
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "emotions": {
            "gentle": {"audio": "refs/gentle.wav", "text": "こんにちは。", "lang": "ja"},
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return pack_dir


@pytest.fixture
async def shiori_env(tmp_path: Path, isolate_test_database: str, monkeypatch: pytest.MonkeyPatch):
    chars_dir = tmp_path / "characters"
    chars_dir.mkdir(parents=True, exist_ok=True)
    settings = get_settings()
    monkeypatch.setattr(type(settings), "characters_dir", property(lambda _self: chars_dir))
    monkeypatch.setenv("CHARACTERS_DIR", str(chars_dir))
    CharacterManager.reset_instance()

    mgr = CharacterManager.get_instance(chars_dir)
    mgr.discover_characters()
    async with get_db(isolate_test_database) as conn:
        await mgr.sync_with_db(conn)

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url=BASE_URL) as client:
        yield client, chars_dir, isolate_test_database

    CharacterManager.reset_instance()


def test_shiori_chat_keeps_the_demo_face_crop_and_stage_position():
    demo_path = Path(__file__).resolve().parents[1] / "frontend/public/demo/script.json"
    demo = json.loads(demo_path.read_text(encoding="utf-8"))["portrait"]
    chat = get_builtin_portrait({"package_id": BUILTIN_SHIORI_ID})
    assert chat is not None
    assert chat["defaultCostume"] == demo["defaultCostume"]
    assert chat["costumes"] == demo["costumes"]


async def test_builtin_shiori_appears_in_lists_with_demo_portrait_and_is_never_default_or_auto_bound(shiori_env):
    client, chars_dir, db_path = shiori_env

    # 1. Present in /api/characters with text_only & demo sprites, active_character_id is None
    chars_resp = await client.get("/api/characters")
    assert chars_resp.status_code == 200
    chars_body = chars_resp.json()
    assert chars_body["active_character_id"] is None
    shiori = next((c for c in chars_body["characters"] if c.get("package_id") == BUILTIN_SHIORI_ID), None)
    assert shiori is not None
    assert shiori["name"] == BUILTIN_SHIORI_NAME
    assert shiori["is_builtin"] is True
    assert shiori["text_only"] is True
    assert shiori["is_default"] is False
    assert shiori["is_active"] is False
    assert shiori["work"] == BUILTIN_SHIORI_WORK
    assert shiori["portrait"] is not None
    sprites = shiori["portrait"]["sprites"]["cardigan"]
    assert set(sprites) == {"gentle", "happy", "shy", "tsundere", "cool"}
    assert all(item["file"].startswith("/static/demo/sprites/") for item in sprites.values())

    # 2. Dedicated portrait endpoint returns enabled=True with demo sprites
    portrait_resp = await client.get(f"/api/characters/{shiori['id']}/portrait")
    assert portrait_resp.status_code == 200
    portrait = portrait_resp.json()
    assert portrait["enabled"] is True
    assert portrait["sprites"]["cardigan"]["shy"]["file"] == "/static/demo/sprites/shy.webp"
    assert portrait["costumes"] == shiori["portrait"]["costumes"]

    # 3. Present in /api/voice/profiles with active_profile_id=None
    voices_resp = await client.get("/api/voice/profiles")
    assert voices_resp.status_code == 200
    voices_body = voices_resp.json()
    assert voices_body["active_profile_id"] is None
    shiori_voice = next(p for p in voices_body["profiles"] if p["id"] == shiori["id"])
    assert shiori_voice["is_builtin"] is True
    assert shiori_voice["text_only"] is True
    assert shiori_voice["is_default"] is False
    assert "Galgame2Voice" in shiori_voice["system_prompt"]

    # 4. Never returned as active/default profile and never auto-bound to new sessions
    async with get_db(db_path) as conn:
        assert await crud.get_active_voice_profile(conn) is None
        sess = await crud.get_or_create_session(conn, "s_auto_check")
        assert sess.voice_profile_id is None

    sess_resp = await client.post("/api/chat/sessions", json={"id": "s_api_auto", "title": "新对话"})
    assert sess_resp.status_code == 200
    assert sess_resp.json()["session"]["voice_profile_id"] is None

    # 5. Installing a user character pack still makes the user pack the default & first item
    _install_user_pack(chars_dir, "alice", "爱丽丝")
    rescan = await client.post("/api/characters/rescan")
    assert rescan.status_code == 200
    chars_after = (await client.get("/api/characters")).json()
    alice = next(c for c in chars_after["characters"] if c["name"] == "爱丽丝")
    assert alice["is_default"] is True
    assert chars_after["active_character_id"] == alice["id"]
    assert chars_after["characters"][0]["name"] == "爱丽丝"
    assert chars_after["characters"][-1]["package_id"] == BUILTIN_SHIORI_ID


async def test_builtin_shiori_cannot_be_deleted_exported_made_default_or_voiced(shiori_env):
    client, _chars_dir, db_path = shiori_env
    shiori = (await client.get("/api/characters")).json()["characters"][0]
    sid = shiori["id"]

    # Cannot delete
    del_resp = await client.delete(f"/api/voice/profiles/{sid}")
    assert del_resp.status_code == 400
    assert "不能删除" in del_resp.json()["detail"]

    # Cannot export as character package
    exp_resp = await client.get(f"/api/characters/{sid}/export")
    assert exp_resp.status_code == 400
    assert "导出" in exp_resp.json()["detail"]

    # Behavior endpoint marks builtin & read-only
    beh_resp = await client.get(f"/api/characters/{sid}/behavior")
    assert beh_resp.status_code == 200
    assert beh_resp.json()["is_builtin"] is True
    assert beh_resp.json()["writable"] is False

    # Cannot set is_default=True
    put_resp = await client.put(f"/api/voice/profiles/{sid}", json={"is_default": True})
    assert put_resp.status_code == 400

    # Cannot regenerate line audio
    regen_resp = await client.post(
        "/api/voice/regenerate-line",
        json={
            "session_id": "s_shiori",
            "line_index": 0,
            "text": "こんにちは。",
            "voice_profile_id": sid,
        },
    )
    assert regen_resp.status_code == 422
    assert "文字角色" in regen_resp.json()["detail"]

    # Switching to Shiori is a safe no-op that never sets active_voice_profile_id
    sw_resp = await client.post("/api/voice/switch", json={"profile_id": sid})
    assert sw_resp.status_code == 200
    async with get_db(db_path) as conn:
        assert await crud.get_active_voice_profile(conn) is None


async def test_shiori_chat_stream_skips_tts_completely_and_includes_acting_menu(shiori_env, monkeypatch):
    client, _chars_dir, db_path = shiori_env
    shiori = (await client.get("/api/characters")).json()["characters"][0]
    sid = shiori["id"]

    await client.post(
        "/api/chat/sessions",
        json={"id": "s_shiori_chat", "title": "和栞聊天", "voice_profile_id": sid},
    )

    reply_payload = json.dumps(
        {
            "lines": [
                {
                    "zh": "你好呀，今天想聊点什么呢？",
                    "ja": "こんにちは、今日は何を話そうか？",
                    "emotion": "happy",
                    "act": {"face": "happy"},
                }
            ]
        },
        ensure_ascii=False,
    )
    fake_llm = _FakeLinesLLM(reply_payload)
    tts_mock = AsyncMock(side_effect=AssertionError("TTS must never be called for built-in text character"))
    tts_service = TtsService(db_path=db_path)
    monkeypatch.setattr(tts_service, "synthesize_to_file", tts_mock)

    chat_service = ChatService(db_path=db_path, tts_service=tts_service)
    monkeypatch.setattr(
        chat_service,
        "_get_active_llm_adapter",
        AsyncMock(return_value=(fake_llm, "fake-model", "custom")),
    )

    events = []
    async for ev in chat_service.stream_chat(
        prompt="你好栞！",
        session_id="s_shiori_chat",
        voice_profile_id=sid,
    ):
        events.append(ev)

    assert tts_mock.await_count == 0
    event_names = [e["event"] for e in events]
    assert "audio_chunk" not in event_names
    assert "audio_chunk_error" not in event_names
    assert "voice_job" not in event_names

    line_audio_events = [e["data"] for e in events if e["event"] == "line_audio"]
    assert len(line_audio_events) == 1
    assert line_audio_events[0]["status"] == "skipped"
    assert line_audio_events[0]["chunks"] == []

    done_events = [e["data"] for e in events if e["event"] == "done"]
    assert len(done_events) == 1
    assert "今天想聊点什么" in done_events[0]["chinese"]

    # System prompt carries Shiori's persona and her 5 expressions from the demo portrait
    sys_msg = fake_llm.received_messages[0].content
    assert "澄川 栞" in sys_msg
    for face in ("gentle", "happy", "shy", "tsundere", "cool"):
        assert face in sys_msg


async def test_shiori_binding_survives_backup_export_and_import_across_different_ids(tmp_path, monkeypatch):
    # Source DB: Shiori gets id=1
    src_db = tmp_path / "src.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(src_db))
    get_settings.cache_clear()
    await init_db(src_db)
    async with get_db(src_db) as conn:
        [src_shiori_id] = await ensure_builtin_characters(conn)
        await conn.commit()
        await crud.upsert_session(
            conn,
            session_id="s_shiori_backup",
            title="和栞的回忆",
            voice_profile_id=src_shiori_id,
            settings_json=json.dumps({"temperature": 0.8, "voiceProfileId": src_shiori_id}),
        )
        await crud.add_message(
            conn,
            MessageCreate(session_id="s_shiori_backup", role="user", content_chinese="你还记得海边吗？"),
        )
        await crud.add_message(
            conn,
            MessageCreate(session_id="s_shiori_backup", role="assistant", content_chinese="当然记得呀！"),
        )
        await crud.upsert_memory(
            conn,
            UserMemoryCreate(
                user_id="default_user",
                character_id=src_shiori_id,
                category="preference",
                fact_key="favorite_drink",
                fact_value="冰美式",
            ),
        )
        await crud.get_or_create_character_affection(conn, user_id="default_user", character_id=src_shiori_id)
        await crud.update_character_affection(
            conn,
            user_id="default_user",
            character_id=src_shiori_id,
            updates=CharacterAffectionUpdate(affection_score=35, interaction_count=4),
        )

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url=BASE_URL) as client:
        export_resp = await client.get("/api/chat/export")
    assert export_resp.status_code == 200
    backup = export_resp.json()
    exported_session = next(s for s in backup["sessions"] if s["id"] == "s_shiori_backup")
    assert exported_session["characterName"] == BUILTIN_SHIORI_NAME

    # Target DB 1: another character occupies id=1, so Shiori gets id=2
    dst_db = tmp_path / "dst.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(dst_db))
    get_settings.cache_clear()
    await init_db(dst_db)
    async with get_db(dst_db) as conn:
        other = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(name="其他角色", gpt_weights_path="a.ckpt", sovits_weights_path="a.pth"),
        )
        [dst_shiori_id] = await ensure_builtin_characters(conn)
        await conn.commit()
    assert other.id == src_shiori_id
    assert dst_shiori_id != src_shiori_id

    import_payload = {
        "sessions": [
            {
                **exported_session,
                "id": "s_import_shiori",
                "created_at": exported_session["createdAt"],
                "updated_at": exported_session["updatedAt"],
            }
        ],
        "companion": backup["companion"],
    }
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url=BASE_URL) as client:
        imp_resp = await client.post("/api/chat/import", json=import_payload)
    assert imp_resp.status_code == 200, imp_resp.text
    imp_body = imp_resp.json()
    assert imp_body["restored_sessions"] == [{"id": "s_import_shiori", "voice_profile_id": dst_shiori_id}]
    assert imp_body["restored_memories"] == 1
    assert imp_body["restored_affection"] == 1

    async with get_db(dst_db) as conn:
        restored = await crud.get_session(conn, "s_import_shiori")
        assert restored is not None
        assert restored.voice_profile_id == dst_shiori_id
        assert json.loads(restored.settings_json)["voiceProfileId"] == dst_shiori_id

    # Target DB 2: brand-new DB where sync_with_db hasn't run yet -> import still restores Shiori binding
    fresh_db = tmp_path / "fresh_dst.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(fresh_db))
    get_settings.cache_clear()
    await init_db(fresh_db)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url=BASE_URL) as client:
        fresh_imp = await client.post("/api/chat/import", json=import_payload)
    assert fresh_imp.status_code == 200, fresh_imp.text
    assert len(fresh_imp.json()["restored_sessions"]) == 1
    restored_id = fresh_imp.json()["restored_sessions"][0]["voice_profile_id"]
    async with get_db(fresh_db) as conn:
        prof = await crud.get_voice_profile(conn, restored_id)
        assert prof is not None and prof.package_id == BUILTIN_SHIORI_ID
