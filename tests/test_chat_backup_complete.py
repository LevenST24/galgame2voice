"""Portable chat backups cover unloaded history, import atomically and stay safe to restore or remove."""
from contextlib import closing
import json
import sqlite3
import wave
from types import SimpleNamespace

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest

from galgame2voice import config
from galgame2voice.database import crud, session
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, immediate_transaction, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import ChatImportRequest, import_chat_sessions
from galgame2voice.services import chat_backup


async def _init_backup_db(tmp_path, monkeypatch, filename):
    db = tmp_path / filename
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db))
    await init_db(db)
    return db


def _app_client():
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080")


def _backup_line(index, zh, ja, emotion, act):
    return {"index": index, "zh": zh, "ja": ja, "emotion": emotion, "act": act, "audio": {"status": "skipped", "chunks": []}}


def _find(backup, session_id):
    return next(s for s in backup["sessions"] if s["id"] == session_id)


async def _restore_copy(client, session, new_id, **overrides):
    restored = await client.post("/api/chat/import", json={"sessions": [{
        **session, "id": new_id, "created_at": session["createdAt"], "updated_at": session["updatedAt"], **overrides}]})
    assert restored.status_code == 200, restored.text
    return _find((await client.get("/api/chat/export")).json(), new_id)


def import_request(*ids):
    return ChatImportRequest(sessions=[{"id": id_, "title": "Imported conversation",
        "settings": {"voiceProfileId": 99, "systemPrompt": "人设"},
        "messages": [{"role": "user", "content": "Remember this"},
                     {"role": "assistant", "content": "I remember", "japanese": "覚えた"}]} for id_ in ids])


async def test_complete_backup_restores_unloaded_history_and_original_dates(tmp_path, monkeypatch):
    db = await _init_backup_db(tmp_path, monkeypatch, "backup.db")
    async with get_db(db) as conn, immediate_transaction(conn):
        await conn.executemany(
            "INSERT INTO sessions(id, title, settings_json) VALUES (?, ?, ?)",
            [(f"s_{index:03}", f"对话 {index}", json.dumps({"temperature": 0.8, "apiKey": "secret-value"})) for index in range(205)],
        )
        await conn.executemany(
            "INSERT INTO messages(session_id, role, content_chinese, content_japanese, created_at) VALUES (?, ?, ?, ?, ?)",
            [("s_000", "user", f"消息 {index}", "日本語", "2024-03-02 01:02:03.456") for index in range(601)],
        )
    async with _app_client() as client:
        pages = [(await client.get(f"/api/chat/sessions?limit=200&offset={offset}")).json() for offset in (0, 200)]
        assert pages[0]["has_more"] is True and pages[1]["has_more"] is False
        assert len({s["id"] for page in pages for s in page["sessions"]}) == 205
        result = await client.get("/api/chat/export")
        assert result.status_code == 200
        backup = result.json()
        assert len(backup["sessions"]) == 205
        assert "secret-value" not in result.text
        session = _find(backup, "s_000")
        assert len(session["messages"]) == 601
        assert (session["messages"][0]["content"], session["messages"][-1]["content"]) == ("消息 0", "消息 600")
        copy = await _restore_copy(client, session, "s_import_restored")
        assert (copy["createdAt"], copy["updatedAt"]) == (session["createdAt"], session["updatedAt"])
        assert [(m["content"], m["japanese"], m["ts"]) for m in copy["messages"]] == [
            (m["content"], m["japanese"], m["ts"]) for m in session["messages"]
        ]


async def test_oversize_backup_fails_explicitly_instead_of_truncating(tmp_path, monkeypatch):
    db = await _init_backup_db(tmp_path, monkeypatch, "size.db")
    monkeypatch.setattr(chat_backup, "MAX_MESSAGES", 1)
    async with get_db(db) as conn:
        for text in ("保留第一句", "保留第二句"):
            await crud.add_message(conn, MessageCreate(session_id="s_full", role="user", content_chinese=text))
    async with _app_client() as client:
        response = await client.get("/api/chat/export")
        assert response.status_code == 413
        assert "data" in response.json()["detail"]
        assert (await client.get("/api/chat/history?session_id=s_full")).json()["count"] == 2


async def test_export_limit_counts_what_the_file_carries_not_stored_audio(tmp_path, monkeypatch):
    """Stored audio chunks are dropped from the export, so they must not push it over the limit."""
    db = await _init_backup_db(tmp_path, monkeypatch, "audio.db")
    line = _backup_line(0, "你好。", "こんにちは。", "happy", {})
    line["audio"] = {"status": "ready", "chunks": [
        {"index": i, "line": 0, "audio_url": f"/audio/cache/{i:04}_{'x' * 80}.wav", "sentence": "こんにちは。"}
        for i in range(20)
    ]}
    async with get_db(db) as conn:
        await crud.add_message(conn, MessageCreate(
            session_id="s_voiced", role="assistant", content_chinese="你好。", content_japanese="こんにちは。", lines=[line]))
    exported_line = json.dumps([_backup_line(0, "你好。", "こんにちは。", "happy", {})], ensure_ascii=False)
    carried = len("你好。") + len("こんにちは。") + len(exported_line)
    monkeypatch.setattr(chat_backup, "MAX_TEXT", carried)
    async with _app_client() as client:
        response = await client.get("/api/chat/export")
        assert response.status_code == 200, response.text
        assert response.json()["sessions"][0]["messages"][0]["lines"][0]["audio"] == {"status": "skipped", "chunks": []}
        monkeypatch.setattr(chat_backup, "MAX_TEXT", carried - 1)
        assert (await client.get("/api/chat/export")).status_code == 413


async def test_removed_reply_format_setting_is_omitted_from_export_and_import(tmp_path, monkeypatch):
    assert "advReplyFormat" not in chat_backup.SESSION_SETTINGS
    db = await _init_backup_db(tmp_path, monkeypatch, "reply-format.db")
    async with get_db(db) as conn, immediate_transaction(conn):
        await conn.execute(
            "INSERT INTO sessions(id, title, settings_json) VALUES (?, ?, ?)",
            ("s_format", "逐句", json.dumps({"advReplyFormat": "legacy", "temperature": 0.8, "apiKey": "secret"})),
        )
    async with _app_client() as client:
        session = _find((await client.get("/api/chat/export")).json(), "s_format")
        copy = await _restore_copy(client, session, "s_import_format",
                                   settings={**session["settings"], "advReplyFormat": "old"})
    for settings in (session["settings"], copy["settings"]):
        assert "advReplyFormat" not in settings and "apiKey" not in settings
        assert settings["temperature"] == 0.8


async def test_chat_import_restores_server_context_and_clears_cross_install_voice(isolate_test_database):
    await session.init_db()
    assert (await import_chat_sessions(import_request("s_import_context")))["count"] == 1
    with closing(sqlite3.connect(isolate_test_database)) as conn:
        settings, profile = conn.execute("SELECT settings_json, voice_profile_id FROM sessions WHERE id='s_import_context'").fetchone()
        assert json.loads(settings)["voiceProfileId"] is None and profile is None
        rows = conn.execute("SELECT role, content_chinese FROM messages WHERE session_id='s_import_context' ORDER BY id").fetchall()
        assert rows == [("user", "Remember this"), ("assistant", "I remember")]


async def test_chat_import_collision_rolls_back_whole_batch(isolate_test_database):
    await session.init_db()
    await import_chat_sessions(import_request("s_import_existing"))
    with pytest.raises(HTTPException, match="409"):
        await import_chat_sessions(import_request("s_import_new", "s_import_existing"))
    with closing(sqlite3.connect(isolate_test_database)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE id='s_import_new'").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='s_import_existing'").fetchone() == (2,)


@pytest.mark.parametrize("ids", [("ordinary-existing-id",), ("s_import_duplicate", "s_import_duplicate")])
def test_chat_import_rejects_invalid_and_duplicate_ids(ids):
    with pytest.raises(ValidationError):
        import_request(*ids)


async def _voices(conn, *names):
    return [await crud.create_voice_profile(conn, VoiceProfileCreate(
        name=name, gpt_weights_path=f"{i}.ckpt", sovits_weights_path=f"{i}.pth")) for i, name in enumerate(names)]


async def test_chat_backup_exports_character_name_and_restores_unique_match_on_import(tmp_path, monkeypatch):
    source_db = await _init_backup_db(tmp_path, monkeypatch, "source.db")
    async with get_db(source_db) as conn:
        [source_profile] = await _voices(conn, "夏目")
        await crud.upsert_session(conn, session_id="s_bound", title="夏目的对话", voice_profile_id=source_profile.id,
                                  settings_json=json.dumps({"temperature": 0.8, "voiceProfileId": source_profile.id}))
        await crud.upsert_session(conn, session_id="s_unbound", title="未绑定对话", voice_profile_id=None,
                                  settings_json=json.dumps({"temperature": 0.6, "voiceProfileId": None}),
                                  update_voice_binding=True)
    async with _app_client() as client:
        export_resp = await client.get("/api/chat/export")
    assert export_resp.status_code == 200
    bound = _find(export_resp.json(), "s_bound")
    assert bound["characterName"] == "夏目"
    assert _find(export_resp.json(), "s_unbound").get("characterName") is None

    target_db = await _init_backup_db(tmp_path, monkeypatch, "target.db")
    async with get_db(target_db) as conn:
        other_profile, target_natsume, _, _ = await _voices(conn, "其他角色", "夏目", "Anna", "ANNA")
    assert target_natsume.id != source_profile.id
    assert other_profile.id == source_profile.id

    def imported(session_id, title, character, voice_id=None):
        item = {"id": session_id, "title": title, "settings": {"temperature": 0.7, "voiceProfileId": voice_id},
                "messages": [{"role": "user", "content": title}]}
        return {**item, "characterName": character} if character else item

    payload = {"sessions": [
        imported("s_import_matched", bound["title"], bound["characterName"]),
        imported("s_import_missing", "找不到同名角色", "不存在的角色"),
        imported("s_import_ambiguous", "有两个同名角色", "Anna"),
        imported("s_import_legacy", "老备份无角色名", None, other_profile.id),
    ]}
    async with _app_client() as client:
        import_resp = await client.post("/api/chat/import", json=payload)
    assert import_resp.status_code == 200, import_resp.text
    body = import_resp.json()
    assert (body["status"], body["count"]) == ("ok", 4)
    assert body["restored_sessions"] == [{"id": "s_import_matched", "voice_profile_id": target_natsume.id}]
    with closing(sqlite3.connect(target_db)) as conn:
        rows = {sess_id: (profile_id, json.loads(settings_json)["voiceProfileId"])
                for sess_id, profile_id, settings_json in conn.execute(
                    "SELECT id, voice_profile_id, settings_json FROM sessions WHERE id LIKE 's_import_%'")}
    assert rows == {"s_import_matched": (target_natsume.id, target_natsume.id), "s_import_missing": (None, None),
                    "s_import_ambiguous": (None, None), "s_import_legacy": (None, None)}


async def test_import_sanitizes_invalid_act_values_without_dropping_lines(tmp_path, monkeypatch):
    await _init_backup_db(tmp_path, monkeypatch, "import-invalid-act.db")
    samples = [
        ("早上好。", "おはよう。", "happy",
         {"face": "smile", "pose": "stand", "motion": "wave", "blush": True, "fx": "sparkle", "extra": "ignored"},
         {"face": "smile", "pose": "stand", "blush": True, "fx": "sparkle"}),
        ("今天天气真好。", "いい天気だね。", "gentle", {"face": None, "motion": ""}, {}),
        ("我们出发吧。", "出かけよう。", "cool",
         {"face": "", "pose": 42, "motion": "nod", "blush": False, "fx": "unknown_fx"},
         {"motion": "nod", "blush": False}),
        ("请多指教。", "よろしくね。", "shy", {"face": 123, "pose": None, "motion": None, "blush": 0, "fx": ""}, {}),
        ("走吧。", "行こう。", "happy", {"face": "wink", "pose": "", "motion": [], "blush": None, "fx": None}, {"face": "wink"}),
    ]
    imported_lines = [_backup_line(i, zh, ja, emo, raw_act) for i, (zh, ja, emo, raw_act, _) in enumerate(samples)]
    expected_lines = [_backup_line(i, zh, ja, emo, clean_act) for i, (zh, ja, emo, _, clean_act) in enumerate(samples)]
    payload = {"sessions": [{"id": "s_import_invalid_act", "title": "非标准演出导入", "messages": [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "早上好。今天天气真好。我们出发吧。请多指教。走吧。",
         "japanese": "おはよう。いい天気だね。出かけよう。よろしくね。行こう。", "lines": imported_lines},
    ]}]}
    async with _app_client() as client:
        response = await client.post("/api/chat/import", json=payload)
        assert response.status_code == 200, response.text
        history = (await client.get("/api/chat/history", params={"session_id": "s_import_invalid_act"})).json()
        assert history["messages"][1]["lines"] == expected_lines
        backup = (await client.get("/api/chat/export")).json()
    assert _find(backup, "s_import_invalid_act")["messages"][1]["lines"] == expected_lines


def _audio_settings(monkeypatch, audio_dir, data_dir):
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(audio_dir=audio_dir, data_dir=data_dir))


@pytest.mark.parametrize("operation", ["delete_session", "clear_session_messages"])
async def test_removing_chat_preserves_shared_cache_reference_and_outside_files(tmp_path, monkeypatch, operation):
    db = tmp_path / "shared.db"
    audio = tmp_path / "audio"
    (audio / "cache").mkdir(parents=True)
    (audio / "references").mkdir()
    outside = tmp_path / "audio-other"
    outside.mkdir()
    paths = [audio / "cache" / "shared.wav", audio / "references" / "voice.wav", outside / "keep.wav"]
    for path in paths:
        path.write_bytes(b"keep this sound")
    _audio_settings(monkeypatch, audio, tmp_path / "data")
    await init_db(db)
    async with get_db(db) as conn:
        for url in ("/audio/cache/shared.wav", "/audio/references/voice.wav", "/audio/../audio-other/keep.wav"):
            await crud.add_message(conn, MessageCreate(session_id="s_remove", role="assistant", content_chinese="声音", audio_url=url))
        await crud.add_message(conn, MessageCreate(session_id="s_keep", role="assistant", content_chinese="共用", audio_url="/audio/cache/shared.wav"))
        assert await getattr(crud, operation)(conn, "s_remove")
        assert len(await crud.get_recent_messages(conn, session_id="s_keep")) == 1
    assert all(path.read_bytes() == b"keep this sound" for path in paths)


async def test_failed_delete_keeps_both_history_and_audio(tmp_path, monkeypatch):
    _audio_settings(monkeypatch, tmp_path, tmp_path / "data")
    audio = tmp_path / "reply.wav"
    audio.write_bytes(b"original")
    db = tmp_path / "failed.db"
    await init_db(db)
    async with get_db(db) as conn:
        await crud.add_message(conn, MessageCreate(session_id="s_keep", role="assistant", content_chinese="原记录", audio_url="/audio/reply.wav"))
        await conn.execute("CREATE TRIGGER prevent_delete BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT, 'failure'); END")
        await conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            await crud.delete_session(conn, "s_keep")
        assert len(await crud.get_recent_messages(conn, session_id="s_keep")) == 1
    assert audio.read_bytes() == b"original"


async def test_clear_session_messages_clears_both_tables_if_present(tmp_path):
    db_p = tmp_path / "dual_table.db"
    await init_db(db_p)
    async with get_db(db_p) as conn:
        await conn.execute("""CREATE TABLE IF NOT EXISTS session_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
            content_chinese TEXT DEFAULT '', content_japanese TEXT DEFAULT '', raw_content TEXT DEFAULT '');""")
        await conn.execute("INSERT INTO session_messages (session_id, role, content_chinese) VALUES ('dual_sess', 'user', 'Dual Table Test');")
        await crud.add_message(conn, MessageCreate(session_id="dual_sess", role="assistant", content_chinese="Dual Table Reply"))
        await conn.commit()
        assert await crud.clear_session_messages(conn, "dual_sess") is True
        for table in ("session_messages", "messages"):
            assert (await (await conn.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id = 'dual_sess';")).fetchone())[0] == 0


async def test_character_name_survives_import_before_characters_are_installed(tmp_path, monkeypatch):
    # New PC: the chat backup goes in before the character packs, so no voice matches yet.
    db = await _init_backup_db(tmp_path, monkeypatch, "fresh.db")
    session_id = "s_import_0123456789abcdef_0"
    backup_session = {
        "id": session_id, "title": "和宁宁的约会", "characterName": "绫地宁宁",
        "settings": {"temperature": 0.7, "voiceProfileId": None},
        "messages": [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好呀。"}],
    }
    async with _app_client() as client:
        imported = await client.post("/api/chat/import", json={"sessions": [backup_session]})
        assert imported.status_code == 200, imported.text
        assert imported.json()["restored_sessions"] == []
        # Opening the chat saves the browser's settings, which know nothing of the name.
        saved = await client.post("/api/chat/sessions", json={
            "id": session_id, "title": "和宁宁的约会", "voice_profile_id": None,
            "settings": {"temperature": 0.9, "voiceProfileId": None}})
        assert saved.status_code == 200, saved.text
        listed = (await client.get("/api/chat/sessions")).json()["sessions"]
        assert "characterName" not in next(s for s in listed if s["id"] == session_id)["settings"]
        async with get_db(db) as conn, immediate_transaction(conn):
            await conn.execute(
                "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text) "
                "VALUES ('绫地宁宁', 'g.ckpt', 's.pth', 'r.wav', 'x')")
        exported = (await client.get("/api/chat/export")).json()
    session = next(s for s in exported["sessions"] if s["id"] == session_id)
    assert session.get("characterName") == "绫地宁宁"
    assert "characterName" not in session["settings"]
    assert session["settings"]["temperature"] == 0.9


async def test_binding_without_settings_clears_character_name_hint(tmp_path, monkeypatch):
    db = await _init_backup_db(tmp_path, monkeypatch, "bind_no_settings.db")
    session_id = "s_import_fedcba9876543210_0"
    backup_session = {
        "id": session_id, "title": "和宁宁的约会", "characterName": "绫地宁宁",
        "settings": {"temperature": 0.7, "voiceProfileId": None},
        "messages": [{"role": "user", "content": "你好"}],
    }
    async with _app_client() as client:
        assert (await client.post("/api/chat/import", json={"sessions": [backup_session]})).status_code == 200
        async with get_db(db) as conn, immediate_transaction(conn):
            cur = await conn.execute(
                "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text) "
                "VALUES ('夏目', 'g.ckpt', 's.pth', 'r.wav', 'x')")
            natsume_id = cur.lastrowid
        # Bind the session to another character without resending settings, then delete that voice.
        bound = await client.post("/api/chat/sessions", json={"id": session_id, "voice_profile_id": natsume_id})
        assert bound.status_code == 200, bound.text
        async with get_db(db) as conn:
            assert await crud.delete_voice_profile(conn, natsume_id)
        exported = (await client.get("/api/chat/export")).json()
    session = next(s for s in exported["sessions"] if s["id"] == session_id)
    assert "characterName" not in session


async def test_browser_keeps_its_chat_id_when_it_puts_an_old_chat_on_a_new_install(tmp_path, monkeypatch):
    """A new install folder starts an empty database; the browser still holds chats saved by the old one."""
    db = await _init_backup_db(tmp_path, monkeypatch, "reinstall.db")
    async with get_db(db) as conn, immediate_transaction(conn):
        await conn.execute("INSERT INTO sessions(id, title) VALUES ('s_other', '别的对话')")
        await conn.execute("INSERT INTO messages(session_id, role, content_chinese) VALUES ('s_other', 'user', '先说的')")
    chat = {
        "id": "s_mx1old_abc123", "title": "和芳乃的约定", "settings": {"voiceProfileId": 2, "temperature": 0.8},
        "messages": [
            {"role": "user", "content": "芳乃，明天一起去神社吧"},
            {"role": "assistant", "content": "好的，我等你。", "japanese": "はい、待っています。"},
        ],
    }
    async with _app_client() as client:
        result = await client.post("/api/chat/import", json={"sessions": [chat]})
        assert result.status_code == 200, result.text
        assert result.json()["restored_sessions"] == []
        history = (await client.get("/api/chat/history", params={"session_id": "s_mx1old_abc123"})).json()["messages"]
        assert [m["content_chinese"] for m in history] == ["芳乃，明天一起去神社吧", "好的，我等你。"]
        assert result.json()["message_ids"] == {"s_mx1old_abc123": [m["id"] for m in history]}
        listed = (await client.get("/api/chat/sessions")).json()["sessions"]
        row = next(s for s in listed if s["id"] == "s_mx1old_abc123")
        assert row["voice_profile_id"] is None and row["settings"]["voiceProfileId"] is None
        again = await client.post("/api/chat/import", json={"sessions": [chat]})
        assert again.status_code == 409


async def test_backup_from_before_a_pack_rename_finds_the_character_by_its_alias(tmp_path, monkeypatch):
    from galgame2voice.database.models import VoiceProfileCreate
    from galgame2voice.services import character_manager

    db = await _init_backup_db(tmp_path, monkeypatch, "rename.db")
    package = tmp_path / "characters" / "murasame"
    package.mkdir(parents=True)
    with wave.open(str(package / "gentle.wav"), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x01\x00" * 8000 * 4)
    (package / "gpt.ckpt").write_bytes(b"x" * 5000)
    (package / "sovits.pth").write_bytes(b"x" * 5000)
    (package / "manifest.json").write_text(json.dumps({
        "id": "murasame", "name": "ムラサメ", "aliases": ["丛雨"], "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": "gentle.wav", "text": "ご主人", "lang": "ja"}},
    }, ensure_ascii=False), encoding="utf-8")
    manager = character_manager.CharacterManager(tmp_path / "characters")
    manager.discover_characters()
    monkeypatch.setattr(character_manager, "get_character_manager", lambda *args: manager)
    async with get_db(db) as conn:
        murasame = await crud.create_voice_profile(
            conn, VoiceProfileCreate(name="ムラサメ", gpt_weights_path="m.ckpt", sovits_weights_path="m.pth"),
        )
        for name in ("Anna", "ANNA"):
            await crud.create_voice_profile(
                conn, VoiceProfileCreate(name=name, gpt_weights_path="a.ckpt", sovits_weights_path="a.pth"),
            )

    def backup_session(session_id: str, character_name: str) -> dict:
        return {"id": session_id, "title": "旧对话", "characterName": character_name,
                "settings": {"voiceProfileId": None}, "messages": [{"role": "user", "content": "早上好"}]}

    async with _app_client() as client:
        response = await client.post("/api/chat/import", json={"sessions": [
            backup_session("s_import_old_name", "丛雨"),
            backup_session("s_import_ambiguous", "Anna"),
            backup_session("s_import_default_name", "Default"),
        ]})
    assert response.status_code == 200, response.text
    assert response.json()["restored_sessions"] == [{"id": "s_import_old_name", "voice_profile_id": murasame.id}]
    with closing(sqlite3.connect(db)) as conn:
        rows = dict(conn.execute("SELECT id, voice_profile_id FROM sessions WHERE id LIKE 's_import_%'").fetchall())
    assert rows == {
        "s_import_old_name": murasame.id,
        "s_import_ambiguous": None,
        "s_import_default_name": None,
    }


async def test_stars_travel_with_the_backup_and_find_their_kept_voice_again(tmp_path, monkeypatch):
    db = await _init_backup_db(tmp_path, monkeypatch, "stars.db")
    line = {**_backup_line(0, "一起走吧", "行こう", "happy", {}), "index": 1}
    async with get_db(db) as conn, immediate_transaction(conn):
        await conn.execute("INSERT INTO sessions(id, title) VALUES ('s_a', '约会')")
        await conn.executemany(
            "INSERT INTO messages(id, session_id, role, content_chinese, content_japanese, created_at, lines_json) "
            "VALUES (?, 's_a', 'assistant', '旧的', 'ふるい', '2026-01-02 03:04:05', ?)",
            [(5, json.dumps([_backup_line(0, "早安", "おはよう", "happy", {}), line])), (6, None)])
        await conn.executemany(
            "INSERT INTO saved_lines(message_id, line_index, session_id, zh, ja, audio_file, said_at) VALUES (?, ?, 's_a', ?, ?, ?, ?)",
            [(5, 1, "一起走吧", "行こう", "kept.wav", "2026-01-02 03:04:05"), (900, 0, "聊天已删", "", "", None)])

    async def saved():
        async with get_db(db) as conn, conn.execute(
            "SELECT message_id, line_index, zh, audio_file FROM saved_lines WHERE message_id <> 900 ORDER BY message_id, line_index"
        ) as cursor:
            return [tuple(row) for row in await cursor.fetchall()]

    async with _app_client() as client:
        backup = (await client.get("/api/chat/export")).json()
        assert backup["savedLines"] == [{"id": "m_5", "line": 1}]
        messages = _find(backup, "s_a")["messages"]
        starred = [{**messages[0], "starred": [1, 7]}, {**messages[1], "starred": [-1]}]

        async def restore(new_id):
            answer = await client.post("/api/chat/import", json={"sessions": [
                {"id": new_id, "title": "约会", "messages": starred}]})
            assert answer.status_code == 200, answer.text
            assert answer.json()["restored_stars"] == 2
            return answer.json()["message_ids"][new_id]

        # Next to the original the copy gets stars of its own, without a voice.
        first = await restore("s_import_copy")
        assert await saved() == [(5, 1, "一起走吧", "kept.wav"), (first[0], 1, "一起走吧", ""), (first[1], -1, "旧的", "")]
        # A chat deleted here takes its old star, voice included.
        async with get_db(db) as conn, immediate_transaction(conn):
            await conn.execute("DELETE FROM messages")
            await conn.execute("DELETE FROM saved_lines WHERE message_id IN (?, ?)", tuple(first))
        second = await restore("s_import_again")
        assert await saved() == [(second[0], 1, "一起走吧", "kept.wav"), (second[1], -1, "旧的", "")]
