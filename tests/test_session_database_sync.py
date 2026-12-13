"""Chat session/history HTTP API stays in sync with the database."""

from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app


@pytest.fixture
async def api(tmp_path, monkeypatch):
    db = tmp_path / "sessions.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db))
    await init_db(db)
    async with AsyncClient(transport=ASGITransport(app=create_app(), raise_app_exceptions=False),
                           base_url="http://127.0.0.1:8080") as client:
        yield SimpleNamespace(db=db, client=client)


async def _voice(db, name):
    async with get_db(db) as conn:
        return await crud.create_voice_profile(conn, VoiceProfileCreate(
            name=name, gpt_weights_path=f"{name}.ckpt", sovits_weights_path=f"{name}.pth"))


async def _sessions(client):
    return {item["id"]: item for item in (await client.get("/api/chat/sessions")).json()["sessions"]}


async def test_session_explicit_null_unbinds_voice_and_empty_settings_clear(api):
    profile = await _voice(api.db, "User voice")
    post = api.client.post
    bound = await post("/api/chat/sessions", json={"id": "s_binding", "voice_profile_id": profile.id,
                                                   "settings": {"voiceProfileId": profile.id}})
    assert bound.status_code == 200
    # A title-only edit must retain a binding; explicit null must clear it.
    renamed = await post("/api/chat/sessions", json={"id": "s_binding", "title": "Renamed"})
    assert renamed.json()["session"]["voice_profile_id"] == profile.id
    unbound = await post("/api/chat/sessions", json={"id": "s_binding", "voice_profile_id": None, "settings": {}})
    assert unbound.status_code == 200
    assert unbound.json()["session"]["voice_profile_id"] is None
    session = (await _sessions(api.client))["s_binding"]
    assert (session["voice_profile_id"], session["settings"]) == (None, {})
    fresh = await post("/api/chat/sessions", json={"id": "s_unbound", "voice_profile_id": None})
    assert fresh.json()["session"]["voice_profile_id"] is None


async def test_session_overview_does_not_restore_a_deleted_voice(api):
    profiles = {name: await _voice(api.db, name) for name in ("kept", "deleted")}
    for name, profile in profiles.items():
        saved = await api.client.post("/api/chat/sessions", json={
            "id": f"s_{name}", "voice_profile_id": profile.id, "settings": {"voiceProfileId": profile.id, "temperature": 0.7}})
        assert saved.status_code == 200
    # Deleted elsewhere (another page, or this page could not save the unbinding).
    async with get_db(api.db) as conn:
        assert await crud.delete_voice_profile(conn, profiles["deleted"].id)
    overview = await _sessions(api.client)
    assert overview["s_deleted"]["voice_profile_id"] is None
    assert overview["s_deleted"]["settings"] == {"voiceProfileId": None, "temperature": 0.7}
    assert overview["s_kept"]["voice_profile_id"] == profiles["kept"].id
    assert overview["s_kept"]["settings"] == {"voiceProfileId": profiles["kept"].id, "temperature": 0.7}


async def test_deleting_a_voice_drops_its_outfit_from_unbound_sessions(api):
    profiles = {name: await _voice(api.db, name) for name in ("kept", "deleted")}
    for name, profile in profiles.items():
        saved = await api.client.post("/api/chat/sessions", json={
            "id": f"s_{name}", "voice_profile_id": profile.id,
            "settings": {"voiceProfileId": profile.id, "advOutfit": "casual"}})
        assert saved.status_code == 200
    async with get_db(api.db) as conn:
        assert await crud.delete_voice_profile(conn, profiles["deleted"].id)
    overview = await _sessions(api.client)
    # The unbound chat shows whichever character is loaded; the deleted one's outfit must not dress it,
    # and a page syncing this copy must not bring the outfit back.
    assert overview["s_deleted"]["settings"] == {"voiceProfileId": None, "advOutfit": ""}
    assert overview["s_kept"]["settings"] == {"voiceProfileId": profiles["kept"].id, "advOutfit": "casual"}


async def test_session_overview_and_history_sync(api):
    async with get_db(api.db) as conn:
        await crud.upsert_session(conn, session_id="s_test_1", title="夏目初次见面")
        await crud.add_message(conn, MessageCreate(session_id="s_test_1", role="user", content_chinese="夏目你好！", content_japanese="こんにちは"))
        await crud.add_message(conn, MessageCreate(session_id="s_test_1", role="assistant", content_chinese="你好呀，欢迎光临咖啡馆！",
                                                   content_japanese="こんにちは、いらっしゃいませ！", audio_url="/audio/chunk_1.wav"))
        # No explicit title: inferred from the first user message.
        await crud.get_or_create_session(conn, session_id="s_test_2")
        await crud.add_message(conn, MessageCreate(session_id="s_test_2", role="user", content_chinese="今天天气真好，想去散步", content_japanese=""))
    client = api.client
    resp = await client.get("/api/chat/sessions")
    assert resp.status_code == 200
    assert resp.json()["count"] >= 2
    sessions = {s["id"]: s for s in resp.json()["sessions"]}
    assert (sessions["s_test_1"]["title"], sessions["s_test_1"]["message_count"]) == ("夏目初次见面", 2)
    assert "欢迎光临" in sessions["s_test_1"]["last_message"]
    assert (sessions["s_test_2"]["title"], sessions["s_test_2"]["message_count"]) == ("今天天气真好，想去散步", 1)

    h_resp = await client.get("/api/chat/history?session_id=s_test_1")
    assert h_resp.status_code == 200
    h_data = h_resp.json()
    assert h_data["count"] == 2
    assert (h_data["messages"][0]["role"], h_data["messages"][0]["content_chinese"]) == ("user", "夏目你好！")
    assert (h_data["messages"][1]["role"], h_data["messages"][1]["audio_url"]) == ("assistant", "/audio/chunk_1.wav")

    up_resp = await client.post("/api/chat/sessions", json={
        "id": "s_test_3", "title": "新建自定义会话", "custom_system_prompt": "你是一只猫娘",
        "settings": {"temperature": 0.85, "top_p": 0.9},
    })
    assert up_resp.status_code == 200
    up_session = up_resp.json()["session"]
    assert (up_session["id"], up_session["title"]) == ("s_test_3", "新建自定义会话")
    assert "猫娘" in up_session["custom_system_prompt"]
    assert (await _sessions(client))["s_test_3"]["settings"]["temperature"] == 0.85

    del_resp = await client.delete("/api/chat/sessions/s_test_1")
    assert del_resp.status_code == 200 and del_resp.json()["success"] is True
    assert (await client.get("/api/chat/history?session_id=s_test_1")).json()["count"] == 0


async def test_session_overview_previews_a_japanese_only_last_reply(api):
    async with get_db(api.db) as conn:
        await crud.upsert_session(conn, session_id="s_ja_only", title="只回了日语")
        await crud.add_message(conn, MessageCreate(session_id="s_ja_only", role="user", content_chinese="早上好", content_japanese=""))
        await crud.add_message(conn, MessageCreate(session_id="s_ja_only", role="assistant", content_chinese="",
                                                   content_japanese="おはようございます！"))
    # A browser that has not loaded this chat shows this line in the drawer and on home.
    assert (await _sessions(api.client))["s_ja_only"]["last_message"] == "おはようございます！"


async def test_session_history_cursor_pagination(api):
    async with get_db(api.db) as conn:
        await crud.upsert_session(conn, session_id="s_long_chat", title="长对话分页测试")
        for idx in range(1, 26):
            await crud.add_message(conn, MessageCreate(session_id="s_long_chat", role="user" if idx % 2 == 1 else "assistant",
                                                       content_chinese=f"第 {idx} 条消息", content_japanese=f"メッセージ {idx}"))
    before = ""
    for expected, has_more in ((range(16, 26), True), (range(6, 16), True), (range(1, 6), False)):
        page = await api.client.get(f"/api/chat/history?session_id=s_long_chat&limit=10{before}")
        assert page.status_code == 200
        data = page.json()
        assert (data["count"], data["has_more"]) == (len(expected), has_more)
        assert [m["content_chinese"] for m in data["messages"]] == [f"第 {i} 条消息" for i in expected]
        if has_more:
            assert data["oldest_id"] == data["messages"][0]["id"]
            before = f"&before_id={data['oldest_id']}"


async def test_characters_rescan_endpoint(api):
    resp = await api.client.post("/api/characters/rescan")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert "discovered_count" in data and "total_profiles" in data


async def test_saving_a_session_bound_to_a_deleted_voice_saves_it_unbound(api):
    gone = await _voice(api.db, "gone")
    async with get_db(api.db) as conn:
        await crud.delete_voice_profile(conn, gone.id)
    assert (await api.client.post("/api/chat/sessions", json={"id": "s_old", "title": "x"})).status_code == 200
    # The page still holds the deleted voice's id in its settings and sends it with every save.
    for session_id in ("s_old", "s_new"):
        saved = await api.client.post("/api/chat/sessions", json={
            "id": session_id, "title": "改个名", "voice_profile_id": gone.id, "settings": {"voiceProfileId": gone.id}})
        assert saved.status_code == 200, saved.text
        assert (saved.json()["session"]["voice_profile_id"], saved.json()["session"]["title"]) == (None, "改个名")
