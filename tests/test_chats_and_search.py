"""Chats in the drawer: create, rename, bind to a character, branch, page through, delete and search."""

import json
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_database_path, get_db
from galgame2voice.main import create_app
from galgame2voice.services import save_slots
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.tts_service import TtsService


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        yield http


async def voices(*names):
    async with get_db() as conn:
        return [(await crud.create_voice_profile(conn, VoiceProfileCreate(
            name=name, gpt_weights_path="g.ckpt", sovits_weights_path="s.pth"))).id for name in names]


async def say(session_id, role, zh, ja="", **fields):
    async with get_db() as conn:
        message = MessageCreate(session_id=session_id, role=role, content_chinese=zh, content_japanese=ja, **fields)
        return (await crud.add_message(conn, message)).id


async def execute(sql, *params):
    async with get_db() as conn:
        await conn.execute(sql, params)
        await conn.commit()


def spoken(zh, ja):
    return [{"index": 0, "zh": zh, "ja": ja, "emotion": "gentle", "act": {"face": "smile"}, "audio": {
        "status": "ready", "chunks": [{"index": 0, "line": 0, "audio_url": "/audio/a1.wav", "sentence": ja}]}}]


async def save(client, session_id, **fields):
    response = await client.post("/api/chat/sessions", json={"id": session_id, **fields})
    assert response.status_code == 200, response.text
    return response.json()["session"]


async def drawer(client):
    return {chat["id"]: chat for chat in (await client.get("/api/chat/sessions")).json()["sessions"]}


async def history(client, session_id, **params):
    response = await client.get("/api/chat/history", params={"session_id": session_id, **params})
    assert response.status_code == 200
    return response.json()


async def test_drawer_shows_title_count_and_last_line_newest_first(client):
    await save(client, "s_named", title="初次见面", custom_system_prompt="猫娘", settings={"temperature": 0.85})
    await save(client, "s_empty")
    await execute("UPDATE sessions SET settings_json = '{bad', updated_at = '2020-01-01' WHERE id = 's_empty'")
    await execute("UPDATE sessions SET updated_at = '2019-01-01' WHERE id = 's_named'")
    await say("s_named", "user", "你好！")
    await say("s_named", "assistant", "", "いらっしゃいませ！")
    await say("s_unnamed", "user", "今天天气\n真好，" + "想去散步" * 9)
    chats = await drawer(client)
    assert list(chats)[-1] == "s_empty"
    assert {key: (chat["title"], chat["message_count"], chat["last_message"]) for key, chat in chats.items()} == {
        "s_named": ("初次见面", 2, "いらっしゃいませ！"), "s_empty": ("新对话", 0, None),
        "s_unnamed": (("今天天气 真好，" + "想去散步" * 9)[:24], 1, "今天天气\n真好，" + "想去散步" * 9)}
    assert (chats["s_named"]["custom_system_prompt"], chats["s_named"]["settings"]) == ("猫娘", {"temperature": 0.85})


async def test_rename_changes_only_the_title(client):
    await save(client, "s_1", title="旧", custom_system_prompt="Keep", settings={"temperature": 0.7})
    renamed = await client.patch("/api/chat/sessions/s_1", json={"title": f"  {'新' * 120}  "})
    assert (renamed.status_code, renamed.json()["title"]) == (200, "新" * 120)
    for title in ("   \t\n ", "x" * 121, None):
        assert (await client.patch("/api/chat/sessions/s_1", json={"title": title})).status_code == 422
    assert (await client.patch("/api/chat/sessions/s_gone", json={"title": "有效"})).status_code == 404
    chat = (await drawer(client))["s_1"]
    assert (chat["title"], chat["custom_system_prompt"], chat["settings"]) == ("新" * 120, "Keep", {"temperature": 0.7})


async def test_chat_keeps_its_character_until_it_is_unbound(client):
    [voice] = await voices("夏目")
    await save(client, "s_1", voice_profile_id=voice, settings={"voiceProfileId": voice})
    assert (await save(client, "s_1", title="改名"))["voice_profile_id"] == voice
    assert (await save(client, "s_1", voice_profile_id=None, settings={}))["voice_profile_id"] is None
    assert (await drawer(client))["s_1"]["settings"] == {}
    async with get_db() as conn:
        await crud.set_active_voice_profile(conn, voice)
    assert (await save(client, "s_new_unbound", voice_profile_id=None))["voice_profile_id"] is None
    assert (await save(client, "s_new"))["voice_profile_id"] == voice


async def test_deleting_a_character_unbinds_its_chats_without_reordering_them(client):
    kept, deleted = await voices("kept", "deleted")
    for name, voice in (("s_kept", kept), ("s_deleted", deleted)):
        await save(client, name, voice_profile_id=voice, settings={"voiceProfileId": voice, "advOutfit": "casual"})
    await execute("INSERT INTO sessions (id, voice_profile_id, settings_json) VALUES ('s_odd', ?, '{bad')", deleted)
    await execute("UPDATE sessions SET updated_at = '2026-01-01 00:00:00' WHERE id <> 's_kept'")
    before = list(await drawer(client))
    assert (await client.delete(f"/api/voice/profiles/{deleted}")).status_code == 200
    chats = await drawer(client)
    assert list(chats) == before == ["s_kept", "s_odd", "s_deleted"]
    assert [(chat["voice_profile_id"], chat["settings"]) for chat in chats.values()] == [
        (kept, {"voiceProfileId": kept, "advOutfit": "casual"}), (None, {}),
        (None, {"voiceProfileId": None, "advOutfit": ""})]
    # The page still holds the deleted voice's id and sends it with every save.
    for session_id in ("s_deleted", "s_brand_new"):
        saved = await save(client, session_id, title="改名", voice_profile_id=deleted)
        assert (saved["voice_profile_id"], saved["title"]) == (None, "改名")


async def test_history_pages_backwards_without_gaps(client):
    for index in range(1, 26):
        await say("s_long", "user" if index % 2 else "assistant", f"第 {index} 条")
    before = {}
    for expected, more in ((range(16, 26), True), (range(6, 16), True), (range(1, 6), False)):
        page = await history(client, "s_long", limit=10, **before)
        assert [m["content_chinese"] for m in page["messages"]] == [f"第 {i} 条" for i in expected]
        assert (page["count"], page["has_more"]) == (len(expected), more)
        before = {"before_id": page["oldest_id"]}


@pytest.mark.parametrize("clear", [False, True])
async def test_deleting_or_clearing_a_chat_leaves_other_chats_and_sounds(client, tmp_path, monkeypatch, clear):
    sound = tmp_path / "shared.wav"
    sound.write_bytes(b"keep")
    for session_id in ("s_1", "s_other"):
        await say(session_id, "assistant", "声音", audio_url=str(sound))
    await execute("CREATE TABLE session_messages (session_id TEXT)")  # left by early versions
    await execute("INSERT INTO session_messages VALUES ('s_1')")
    url = "/api/chat/history?session_id=s_1" if clear else "/api/chat/sessions/s_1"
    last_table = "messages" if clear else "sessions"
    await execute(f"CREATE TRIGGER stop BEFORE DELETE ON {last_table} BEGIN SELECT RAISE(ABORT, 'disk'); END")
    assert (await client.delete(url)).status_code >= 500
    assert (await history(client, "s_1"))["count"] == 1
    await execute("DROP TRIGGER stop")
    assert (await client.delete(url)).json()["success"] is True
    assert (await client.delete(url)).json()["success"] is False
    assert (await history(client, "s_1"))["count"] == 0 and (await history(client, "s_other"))["count"] == 1
    assert ("s_1" in await drawer(client)) is clear and sound.read_bytes() == b"keep"
    listed = (await client.get("/api/chat/sessions")).json()
    assert listed["deleted_session_ids"] == ([] if clear else ["s_1"])
    assert (await client.delete(url.replace("s_1", "s_other"))).json()["success"] is True
    if clear:
        async with get_db() as conn, conn.execute("SELECT * FROM session_messages") as rows:
            assert await rows.fetchall() == []
    else:
        assert (await client.post("/api/chat/sessions", json={"id": "s_1"})).status_code == 404


async def test_branch_copies_the_chat_up_to_the_chosen_line(client):
    [voice] = await voices("夏目")
    settings = {"voiceProfileId": voice, "temperature": 0.65}
    await save(client, "s_1", title="星" * 120, voice_profile_id=voice, custom_system_prompt="温柔", settings=settings)
    ask = await say("s_1", "user", "去喝茶吗？")
    reply = await say("s_1", "assistant", "走吧。", "行こう。", lines=spoken("走吧。", "行こう。"), reply_to_message_id=ask,
                      audio_url="/audio/a1.wav")
    await say("s_1", "user", "带了蛋糕。")
    other = await say("s_other", "user", "别的")
    made = (await client.post("/api/chat/sessions/s_1/fork", json={"up_to_message_id": reply})).json()
    branch = made["session"]
    assert (made["copied_messages"], branch["message_count"], branch["voice_profile_id"]) == (2, 2, voice)
    assert (branch["custom_system_prompt"], branch["settings"]) == ("温柔", settings)
    assert len(branch["title"]) <= 120 and branch["title"].endswith("星 · 分支")
    copied = {int(old): new for old, new in made["message_id_map"].items()}
    question, answer = (await history(client, branch["id"]))["messages"]
    assert [question["id"], answer["id"], answer["reply_to_message_id"]] == [copied[ask], copied[reply], copied[ask]]
    assert (answer["lines"], answer["audio_url"]) == (spoken("走吧。", "行こう。"), "/audio/a1.wav")
    assert (await history(client, "s_1"))["count"] == 3
    whole = (await client.post("/api/chat/sessions/s_1/fork", json={"title": " 另一条路 "})).json()
    assert (whole["copied_messages"], whole["session"]["title"]) == (3, "另一条路")
    before = set(await drawer(client))
    for url, body in (("s_gone", {}), ("s_1", {"up_to_message_id": other})):
        assert (await client.post(f"/api/chat/sessions/{url}/fork", json=body)).status_code == 404
    assert set(await drawer(client)) == before


async def test_a_save_opens_the_chat_as_it_was(client):
    [voice] = await voices("夏目")
    settings = {"voiceProfileId": voice, "advWeather": "rain"}
    await save(client, "s_1", title="雨天", voice_profile_id=voice, settings=settings)
    empty = await client.post("/api/saves", json={"session_id": "s_1"})
    assert empty.status_code == 409 and "还没有开始" in empty.json()["detail"]
    ask = await say("s_1", "user", "去喝茶吗？")
    await say("s_1", "assistant", "走吧。", "行こう。", lines=spoken("走吧。", "行こう。"), reply_to_message_id=ask)
    picture = "data:image/jpeg;base64,/9j/"
    made = (await client.post("/api/saves", json={"session_id": "s_1", "picture": picture})).json()["id"]
    assert (await client.post("/api/saves", json={"session_id": "s_1", "picture": "javascript:x"})).status_code == 422
    await say("s_1", "user", "算了")
    await client.delete("/api/chat/sessions/s_1")
    [shown] = (await client.get("/api/saves")).json()["saves"]
    assert (shown["character_name"], shown["title"], shown["last_line"], shown["picture"], shown["message_count"]) == (
        "夏目", "雨天", "走吧。", picture, 2)
    assert await drawer(client) == {}, "a save is not a chat"
    for _ in range(2):
        loaded = (await client.post(f"/api/saves/{made}/load")).json()
        chat = loaded["session"]
        assert (chat["title"], chat["voice_profile_id"], chat["settings"]) == ("雨天 · 读档", voice, settings)
        question, answer = (await history(client, chat["id"]))["messages"]
        assert (answer["id"], answer["reply_to_message_id"]) == (loaded["last_message_id"], question["id"])
        assert answer["lines"] == spoken("走吧。", "行こう。")
    assert len(await drawer(client)) == 2
    await execute("DELETE FROM voice_profiles WHERE id = ?", voice)
    gone = await client.post(f"/api/saves/{made}/load")
    assert gone.status_code == 409 and "重新导入" in gone.json()["detail"]
    await client.delete(f"/api/saves/{made}")
    assert (await client.get("/api/saves")).json()["saves"] == []
    assert (await client.post(f"/api/saves/{made}/load")).status_code == 404


async def test_saves_have_a_limit(client, monkeypatch):
    monkeypatch.setattr(save_slots, "MAX_SAVES", 1)
    await say("s_1", "user", "你好")
    codes = [(await client.post("/api/saves", json={"session_id": "s_1"})).status_code for _ in range(2)]
    assert codes == [200, 409]
    assert (await client.get("/api/saves/count")).json() == {"count": 1}


async def find(client, query, status=200, **params):
    response = await client.get("/api/chat/search", params={"q": query, **params})
    assert response.status_code == status, response.text
    return response.json()


@pytest.fixture
async def messages(client):
    sakura, yuki = await voices("Sakura", "Yuki")
    await save(client, "s_sakura", title="屋顶", voice_profile_id=sakura)
    await save(client, "s_yuki", voice_profile_id=yuki)
    reply = spoken("一起数星星！", "一緒に星を数えよう！") + [{**spoken("有流星雨。", "流星群\nだよ。")[0], "index": 1}]
    ids = [await say("s_sakura", "user", "今晚看星星吧"),
           await say("s_sakura", "assistant", "一起数星星！", "一緒に星を数えよう！", lines=reply),
           await say("s_yuki", "user", "特殊 100%_raw\\path 星星 Alpha"), await say("s_yuki", "assistant", "没有")]
    for minute, message in enumerate(ids):
        await execute("UPDATE messages SET created_at = ? WHERE id = ?", f"2026-01-01 10:0{minute}:00", message)
    # Lines stored by old versions, or damaged, must neither match by their keys nor break the search.
    for raw in ('["星星"]', '{"zh": "星星"}', "[null, 3]", '"星星"', "{corrupt"):
        await execute("INSERT INTO messages (session_id, role, content_chinese, lines_json, created_at) "
                      "VALUES ('s_yuki', 'assistant', '旧格式', ?, '2025-01-01 00:00:00')", raw)
    return sakura, ids


async def test_search_finds_text_in_either_language_and_never_the_stored_format(client, messages):
    _, [first, second, third, _] = messages
    page = await find(client, " 星星 ")
    assert [hit["message_id"] for hit in page["results"]] == [third, second, first]
    assert (page["query"], page["total"], page["has_more"], page["next_cursor"]) == ("星星", 3, False, None)
    assert [hit["session_title"] for hit in page["results"]] == ["特殊 100%_raw\\path 星星 Alph", "屋顶", "屋顶"]
    assert page["results"][0]["created_at"] == "2026-01-01T10:02:00Z"
    [hit] = (await find(client, "流星群"))["results"]
    assert (hit["message_id"], hit["snippet"]) == (second, "流星群 だよ。")
    totals = {query: (await find(client, query))["total"] for query in (
        "100%", "%", "_raw", "\\path", "ALPHA", "旧格式", "audio", "gentle", "face", "chunks", "ready", "corrupt")}
    assert totals == {"100%": 1, "%": 1, "_raw": 1, "\\path": 1, "ALPHA": 1, "旧格式": 5, "audio": 0, "gentle": 0,
                      "face": 0, "chunks": 0, "ready": 0, "corrupt": 0}


async def test_search_filters_and_rejects_unusable_input(client, messages):
    sakura, [first, second, _, _] = messages
    for params, expected in (({"character_id": sakura}, [second, first]), ({"role": "assistant"}, [second]),
                             ({"character_id": sakura, "role": "user"}, [first]), ({"offset": 2}, [first]),
                             ({"offset": 9}, [])):
        assert [hit["message_id"] for hit in (await find(client, "星星", **params))["results"]] == expected, params
    for query, params in ((" \t", {}), ("a" * 201, {}), ("星", {"role": "system"}), ("星", {"cursor": "WzEsMl0"}),
                          ("星", {"cursor": "bad"})):
        await find(client, query, status=422, **params)


async def test_next_search_page_neither_repeats_nor_skips_when_messages_change(client, messages):
    _, [first, second, third, _] = messages
    page = await find(client, "星星", limit=1)
    assert ([hit["message_id"] for hit in page["results"]], page["total"], page["has_more"]) == ([third], 3, True)
    await say("s_sakura", "user", "又看到星星了")
    await execute("DELETE FROM messages WHERE id = ?", third)
    await execute("UPDATE messages SET created_at = '2026-01-01 10:01:00' WHERE id = ?", first)
    page = await find(client, "星星", limit=1, cursor=page["next_cursor"])
    assert ([hit["message_id"] for hit in page["results"]], page["total"], page["has_more"]) == ([second], None, True)
    page = await find(client, "星星", limit=1, cursor=page["next_cursor"])
    assert ([hit["message_id"] for hit in page["results"]], page["next_cursor"]) == ([first], None)


@pytest.mark.parametrize("before,after,snippet", [
    (0, 200, "星星" + "x" * 137 + "…"), (200, 0, "…" + "x" * 137 + "星星"),
    (200, 200, "…" + "x" * 68 + "星星" + "x" * 68 + "…"),
])
async def test_long_line_is_cut_around_the_match(client, before, after, snippet):
    await say("s_1", "user", "x" * before + "星星" + "x" * after)
    assert (await find(client, "星星"))["results"][0]["snippet"] == snippet


async def test_shiori_answers_in_character_without_a_voice(client, monkeypatch, tmp_path):
    monkeypatch.setattr(type(get_settings()), "characters_dir", property(lambda _self: tmp_path))
    await client.post("/api/characters/rescan")
    [shiori] = (await client.get("/api/characters")).json()["characters"]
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
    assert all(word in asked[0].content for word in ("澄川 栞", *shiori["portrait"]["sprites"]["cardigan"]))
