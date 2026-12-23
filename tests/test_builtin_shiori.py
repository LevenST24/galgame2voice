"""Shiori, the character that comes with the app: text only, always there, never in the way of the player's own."""

import json
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_database_path, get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.builtin_characters import BUILTIN_SHIORI_ID
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.tts_service import TtsService
from tests.helpers.audio import write_test_wav

SPRITES = {"gentle", "happy", "shy", "tsundere", "cool"}


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(type(get_settings()), "characters_dir", property(lambda _self: tmp_path / "characters"))
    (tmp_path / "characters").mkdir()
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        await http.post("/api/characters/rescan")
        yield http


async def characters(client):
    listed = (await client.get("/api/characters")).json()
    return listed["active_character_id"], listed["characters"]


async def test_shiori_is_listed_but_never_chosen_for_the_player(client, tmp_path):
    active, [shiori] = await characters(client)
    assert (active, shiori["name"], shiori["package_id"]) == (None, "澄川 栞", BUILTIN_SHIORI_ID)
    assert (shiori["is_builtin"], shiori["text_only"], shiori["is_default"]) == (True, True, False)
    assert set(shiori["portrait"]["sprites"]["cardigan"]) == SPRITES
    assert (await client.post("/api/chat/sessions", json={"id": "s_1"})).json()["session"]["voice_profile_id"] is None
    refused = [await client.delete(f"/api/voice/profiles/{shiori['id']}"),
               await client.get(f"/api/characters/{shiori['id']}/export"),
               await client.put(f"/api/voice/profiles/{shiori['id']}", json={"is_default": True})]
    assert [answer.status_code for answer in refused] == [400, 400, 400] and "不能删除" in refused[0].json()["detail"]
    assert (await client.post("/api/voice/switch", json={"profile_id": shiori["id"]})).status_code == 200
    assert (await characters(client))[0] is None
    # The player's own character goes first and becomes the default.
    pack = tmp_path / "characters" / "alice"
    write_test_wav(pack / "gentle.wav", duration_sec=4.0)
    for name in ("gpt.ckpt", "sovits.pth"):
        (pack / name).write_bytes(b"w" * 1024)
    (pack / "manifest.json").write_text(json.dumps({
        "id": "alice", "name": "爱丽丝", "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": "gentle.wav", "text": "こんにちは。", "lang": "ja"}}}), encoding="utf-8")
    await client.post("/api/characters/rescan")
    active, [alice, last] = await characters(client)
    assert (alice["name"], alice["is_default"], active, last["id"]) == ("爱丽丝", True, alice["id"], shiori["id"])


async def test_shiori_answers_in_character_without_a_voice(client, monkeypatch):
    _, [shiori] = await characters(client)
    asked = []

    class Model:
        async def stream_chat(self, messages, model, **_kwargs):
            asked.extend(messages)
            yield json.dumps({"lines": [{"zh": "你好呀。", "ja": "こんにちは。", "emotion": "happy", "act": {}}]})

    voice = TtsService(db_path=get_database_path())
    monkeypatch.setattr(voice, "synthesize_to_file", AsyncMock(side_effect=AssertionError("no voice")))
    service = ChatService(db_path=get_database_path(), tts_service=voice)
    monkeypatch.setattr(service, "_get_active_llm_adapter", AsyncMock(return_value=(Model(), "m", "custom")))
    events = [event async for event in service.stream_chat("你好！", session_id="s_1", voice_profile_id=shiori["id"])]
    by_name = {event["event"]: event["data"] for event in events}
    assert by_name["done"]["chinese"] == "你好呀。" and by_name["line_audio"]["status"] == "skipped"
    assert not {"audio_chunk", "audio_chunk_error", "voice_job"} & set(by_name)
    assert all(word in asked[0].content for word in ("澄川 栞", *SPRITES))


async def test_shiori_chats_find_her_again_on_a_computer_that_never_started(client, tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "fresh.db"))
    await init_db()
    chat = {"id": "s_import_1", "title": "回忆", "characterName": "澄川 栞", "messages": []}
    companion = {"affection": [{"character_name": "澄川 栞", "score": 35, "interaction_count": 4}]}
    answer = (await client.post("/api/chat/import", json={"sessions": [chat], "companion": companion})).json()
    assert answer["restored_affection"] == 1
    [restored] = answer["restored_sessions"]
    async with get_db() as conn, conn.execute("SELECT id, package_id FROM voice_profiles") as rows:
        assert [tuple(row) for row in await rows.fetchall()] == [(restored["voice_profile_id"], BUILTIN_SHIORI_ID)]
