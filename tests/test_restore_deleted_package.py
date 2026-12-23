"""Deleting a pack voice says: to restore, move the folder back into characters/ and press 扫描.

The memories and affection are kept on delete (migration v7); the restored pack gets a old
profile id back and must pick them up again rather than come back as a stranger.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, UserMemoryCreate
from galgame2voice.database.session import get_db
from galgame2voice.services.character_manager import CharacterManager
from tests.test_character_voice_catalog import _app_http, _init_isolated_env, _install_character_package


async def _ann(http):
    chars = (await http.get("/api/characters")).json()["characters"]
    return next((row for row in chars if row["name"] == "Ann"), None)


async def test_restoring_a_deleted_pack_keeps_its_memories_and_affection(tmp_path: Path, isolate_test_database, monkeypatch):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    try:
        _install_character_package(tmp_path, "ann", "Ann")
        async with _app_http() as http:
            assert (await http.post("/api/characters/rescan")).status_code == 200
            ann = await _ann(http)
            async with get_db() as conn:
                await crud.get_or_create_character_affection(conn, user_id="default_user", character_id=ann["id"])
                await crud.update_character_affection(
                    conn, "default_user", ann["id"], CharacterAffectionUpdate(affection_score=80, affection_level=4)
                )
                await crud.upsert_memory(conn, UserMemoryCreate(
                    user_id="default_user", character_id=ann["id"], category="nickname",
                    fact_key="nickname", fact_value="小雨",
                ))
            before = await _ann(http)
            level = before["affection"]["affection_level"]
            assert level > 1

            res = await http.delete(f"/api/voice/profiles/{ann['id']}")
            assert res.status_code == 200, res.text
            assert (tmp_path / res.json()["moved_to"] / ".deleted_profile_id").read_text() == str(ann["id"])
            # Follow the toast: move the folder back into characters/ and press 扫描.
            shutil.move(str(tmp_path / res.json()["moved_to"]), str(tmp_path / "characters" / "ann"))
            assert (await http.post("/api/characters/rescan")).status_code == 200

            after = await _ann(http)
            assert after is not None
            assert not (tmp_path / "characters" / "ann" / ".deleted_profile_id").exists()
            mems = (await http.get(f"/api/characters/memories?character_id={after['id']}")).json()["memories"]
            assert after["affection"] is not None and after["affection"]["affection_level"] == level
            assert [m["fact_value"] for m in mems] == ["小雨"]
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()


async def test_importing_a_deleted_character_again_brings_back_its_chats_and_diary(tmp_path: Path, isolate_test_database, monkeypatch):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()

    async def bound(conn):
        rows = await (await conn.execute("SELECT id, voice_profile_id, settings_json FROM sessions ORDER BY id")).fetchall()
        return [(row[0], row[1], json.loads(row[2])["voiceProfileId"]) for row in rows]

    try:
        _install_character_package(tmp_path, "ann", "Ann")
        _install_character_package(tmp_path, "bea", "Bea")
        async with _app_http() as http:
            assert (await http.post("/api/characters/rescan")).status_code == 200
            old = (await _ann(http))["id"]
            other = next(row["id"] for row in (await http.get("/api/characters")).json()["characters"] if row["name"] == "Bea")
            async with get_db() as conn:
                for session_id in ("kept", "moved"):
                    await crud.upsert_session(
                        conn, session_id=session_id, voice_profile_id=old, settings_json=json.dumps({"voiceProfileId": old}))
                await conn.execute(
                    "INSERT INTO diary_entries (voice_profile_id, day, text, written_at) VALUES (?, '2026-12-23', '日记', '2026-12-23 09:00:00')",
                    (old,),
                )
                await conn.commit()
            assert (await http.delete(f"/api/voice/profiles/{old}")).status_code == 200
            async with get_db() as conn:
                assert await bound(conn) == [("kept", None, None), ("moved", None, None)]
                # The player went on with this chat and somebody else.
                await crud.upsert_session(
                    conn, session_id="moved", voice_profile_id=other, settings_json=json.dumps({"voiceProfileId": other}))
                await conn.commit()

            # A folder deleted on another computer, whose number was Ann's here.
            _install_character_package(tmp_path, "cat", "Cat")
            (tmp_path / "characters" / "cat" / ".deleted_profile_id").write_text(str(old))
            assert (await http.post("/api/characters/rescan")).status_code == 200
            assert old not in {row["id"] for row in (await http.get("/api/characters")).json()["characters"]}

            # The same pack from its zip, not from the backup folder.
            _install_character_package(tmp_path, "ann", "Ann")
            assert (await http.post("/api/characters/rescan")).status_code == 200
            assert (await _ann(http))["id"] == old
            async with get_db() as conn:
                assert await bound(conn) == [("kept", old, old), ("moved", other, other)]
            diary = (await http.get("/api/diary", params={"session_id": "kept"})).json()
            assert [entry["text"] for entry in diary["entries"]] == ["日记"]
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()
