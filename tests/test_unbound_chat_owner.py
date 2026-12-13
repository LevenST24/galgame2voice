"""Memories and affection from a chat with no character stay off the first character imported later."""

from contextlib import closing
import sqlite3

from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


async def _system_prompt(db, session_id, user_prompt):
    async with get_db(db) as conn:
        messages = await build_chat_context(
            conn=conn, session_id=session_id, user_prompt=user_prompt,
            session_manager=SessionManager(db_path=db), memory_service=MemoryService(db_path=db),
        )
    return messages[0].content


async def test_chat_without_character_keeps_its_memories_and_affection_to_itself(isolate_test_database):
    db = isolate_test_database
    # No character imported yet: chat resolves no voice profile, so the owner id comes in as None.
    async with get_db(db) as conn:
        await crud.upsert_session(conn, session_id="plain", voice_profile_id=None)
    await MemoryService(db_path=db).process_user_message("default_user", None, "我喜欢红茶，叫我小林")
    await AffectionService(db_path=db).handle_turn_affection(
        user_id="default_user", character_id=None, user_text="你真可爱", assistant_text="谢谢",
    )
    assert "红茶" in await _system_prompt(db, "plain", "喝什么好呢")

    # The player then imports their first character, which gets voice profile id 1.
    with closing(sqlite3.connect(db)) as raw, raw:
        raw.execute(
            "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path,"
            " prompt_text, is_default) VALUES (1, '芳乃', 'a.ckpt', 'a.pth', 'a.wav', 'テスト', 1);"
        )
    async with get_db(db) as conn:
        await crud.upsert_session(conn, session_id="yoshino", voice_profile_id=1)
        assert await crud.list_character_memories(conn, "default_user", 1) == []
        affection = await crud.get_or_create_character_affection(conn, user_id="default_user", character_id=1)
        assert (affection.interaction_count, affection.custom_nickname) == (0, None)
    prompt = await _system_prompt(db, "yoshino", "喝什么好呢")
    assert "红茶" not in prompt and "小林" not in prompt


async def test_memory_tab_lists_and_deletes_a_characterless_chats_memories(isolate_test_database):
    db = isolate_test_database
    async with get_db(db) as conn:
        await crud.upsert_session(conn, session_id="plain", voice_profile_id=None)
    await MemoryService(db_path=db).process_user_message("default_user", None, "我喜欢红茶")
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        data = (await client.get("/api/characters/memories", params={"session_id": "plain"})).json()
        assert data["character_name"] is None
        [tea] = data["memories"]
        assert tea["fact_value"] == "红茶"
        res = await client.delete(
            f"/api/characters/{data['character_id']}/memories/{tea['id']}", params={"session_id": "plain"}
        )
        assert res.status_code == 200
    assert "红茶" not in await _system_prompt(db, "plain", "喝什么好呢")
