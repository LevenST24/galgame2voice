"""A chat backup moves every chat, memory, affection, diary, star and setting without loss or duplicates."""

import json

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, immediate_transaction, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import ImportedSession
from galgame2voice.services import chat_backup, pictures

SETTINGS = {
    "advPlayerName": "P" + "👩🏽‍💻" * 39, "advPrimaryLanguage": "ja", "advSubtitleLanguage": "zh",
    "advWindowOpacity": 0,
    "advTextIntervalMs": 100, "advInterruptVoice": False, "advAutoBaseMs": 6000, "advAutoPerCharMs": 200,
    "advAutoMode": "normal", "advReplyLength": "medium", "advNarration": True, "advOfferIdeas": True, "advIdleOpening": "5", "advOutfit": "uniform_2",
    "advBlink": True, "advLipSync": True, "advBackground": "cafe/stella", "advBgTime": "evening", "advWeather": "rain", "temperature": 0.8,
}


@pytest.fixture
def computer(tmp_path, monkeypatch):
    """Switches to another install: its own database holding the given characters. Returns their ids."""
    async def switch(name, *characters):
        monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / f"{name}.db"))
        await init_db()
        voices = [VoiceProfileCreate(name=character, gpt_weights_path="g.ckpt", sovits_weights_path="s.pth")
                  for character in characters]
        async with get_db() as conn:
            return [(await crud.create_voice_profile(conn, voice)).id for voice in voices]
    return switch


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        yield http


async def execute(sql, *rows):
    async with get_db() as conn, immediate_transaction(conn):
        await conn.executemany(sql, rows or [()])


async def read(sql):
    async with get_db() as conn, conn.execute(sql) as cursor:
        return [tuple(row) for row in await cursor.fetchall()]


async def export(client):
    response = await client.get("/api/chat/export")
    assert response.status_code == 200, response.text
    return response.json()


async def restore(client, *sessions, status=200, **extra):
    response = await client.post("/api/chat/import", json={"sessions": list(sessions), **extra})
    assert response.status_code == status, response.text
    return response.json()


def chat(session_id, character=None, **fields):
    return {"id": session_id, "title": "旧对话", "messages": [{"role": "user", "content": "周末去看海吧"}],
            **({"characterName": character} if character else {}), **fields}


def line(index, zh, ja, act=None, audio=None):
    return {"index": index, "zh": zh, "ja": ja, "emotion": "happy", "act": act or {},
            "audio": audio or {"status": "skipped", "chunks": []}}


def memory(key, value="值", character="澄川 栞", **fields):
    return {"character_name": character, "category": "promise", "fact_key": key, "fact_value": value, **fields}


def affection(score, count, character="澄川 栞", **fields):
    return {"character_name": character, "score": score, "interaction_count": count, **fields}


async def test_long_history_settings_lines_and_pictures_come_back_exactly(computer, client):
    [voice] = await computer("old", "澄川 栞")
    await execute("INSERT INTO sessions(id, title, settings_json, voice_profile_id, custom_system_prompt) "
                  "VALUES (?, ?, ?, ?, ?)", *((f"s_{i:03}", f"对话 {i}", json.dumps({**SETTINGS, "apiKey": "secret"}),
                                               voice, "人设") for i in range(205)))
    shown = {5: pictures.save_picture(b"\x89PNG\r\n\x1a\n"), 6: "0" * 32 + ".png"}
    voiced = line(0, "你好。", "こんにちは。", {"face": "smile"}, {"status": "ready", "chunks": [
        {"index": 0, "line": 0, "audio_url": "/audio/cache/a.wav", "sentence": "こんにちは。"}]})
    await execute("INSERT INTO messages(session_id, role, content_chinese, content_japanese, created_at, lines_json, "
                  "picture) VALUES ('s_000', 'assistant', ?, 'こんにちは。', '2024-03-02 01:02:03.456', ?, ?)",
                  *((f"消息 {i}", json.dumps([voiced]), shown.get(i, "")) for i in range(601)))
    backup = await export(client)
    assert backup["format"] == "galgame2voice.chat" and "secret" not in json.dumps(backup)
    assert len({s["id"] for s in backup["sessions"]}) == 205
    original = next(s for s in backup["sessions"] if s["id"] == "s_000")
    assert original["settings"] == {**SETTINGS, "voiceProfileId": voice, "systemPrompt": "人设"}
    assert [m["content"] for m in original["messages"]] == [f"消息 {i}" for i in range(601)]
    assert [original["messages"][i]["picture"] for i in shown] == list(shown.values())
    assert original["messages"][0]["lines"] == [line(0, "你好。", "こんにちは。", {"face": "smile"})]

    _, voice = await computer("new", "占位角色", "澄川 栞")
    moved = {**original, "id": "s_import_1", "created_at": original["createdAt"], "updated_at": original["updatedAt"]}
    answer = await restore(client, moved)
    assert answer["restored_sessions"] == [{"id": "s_import_1", "voice_profile_id": voice}]
    [copy] = (await export(client))["sessions"]
    ids = [f"m_{i}" for i in answer["message_ids"]["s_import_1"]]
    assert [message.pop("id") for message in copy["messages"]] == ids and len(set(ids)) == 601
    for message in original["messages"]:
        message.pop("id")
    original["messages"][6].pop("picture")  # its file never came along
    assert copy == {**original, "id": "s_import_1", "settings": {**original["settings"], "voiceProfileId": voice}}


async def test_memories_affection_and_diary_move_to_the_same_character_under_another_id(computer, client):
    shiori, deleted = await computer("old", "澄川 栞", "已删除角色")
    await execute("INSERT INTO user_memories (character_id, category, fact_key, fact_value, confidence, fulfilled_at, "
                  "updated_at) VALUES (?, 'promise', ?, ?, 0.9, ?, '2026-12-14 04:10:00')",
                  (shiori, "sea", "一起看海", "2026-12-14 04:10:00"), (0, "job", "学生", None),
                  (deleted, "x", "孤立", None))
    await execute("INSERT INTO character_affection (user_id, character_id, affection_score, affection_level, "
                  "current_emotion, interaction_count, last_interaction_date, unlocked_dialogues, custom_nickname, "
                  "updated_at) VALUES ('default_user', ?, 62, 4, 'shy', 18, '2026-12-14', '[\"ms_60\"]', '昂晴', "
                  "'2026-12-14 04:10:00')", (shiori,), (deleted,))
    diary = "INSERT INTO diary_entries (voice_profile_id, day, text, written_at) VALUES (?, ?, ?, '2026-12-23 09:00')"
    await execute(diary, (shiori, "2026-12-22", "昨天"), (shiori, "2026-12-23", "今天"), (999, "2026-12-23", "孤立"))
    async with get_db() as conn:
        assert await crud.delete_voice_profile(conn, deleted)
    companion = (await export(client))["companion"]
    assert [m["fact_key"] for m in companion["memories"]] == ["job", "sea"]
    assert [entry["day"] for entry in companion["diary"]] == ["2026-12-23", "2026-12-22"]

    # The other computer lists the character under another id and spells the name without a space.
    other, here = await computer("new", "占位角色", "澄川栞")
    await execute(diary, (here, "2026-12-23", "这台电脑上写的"))
    companion["memories"].append(memory("skip", character="未安装角色"))
    companion["affection"].append(affection(80, 30, "未安装角色"))
    companion["diary"] += [{"character_name": "未安装角色", "day": "2026-12-20", "text": "x"},
                           {"character_name": "澄川 栞", "day": "昨天", "text": "x"}, 7]
    answer = await restore(client, chat("s_import_1"), companion=companion)
    assert [answer[f"restored_{part}"] for part in ("memories", "affection", "diary")] == [2, 1, 1]
    assert await read("SELECT character_id, category, fact_key, fact_value, confidence, fulfilled_at, updated_at "
                      "FROM user_memories ORDER BY character_id") == [
        (0, "promise", "job", "学生", 0.9, None, "2026-12-14 04:10:00"),
        (here, "promise", "sea", "一起看海", 0.9, "2026-12-14 04:10:00", "2026-12-14 04:10:00")]
    state = await read("SELECT character_id, affection_score, affection_level, current_emotion, interaction_count, "
                       "last_interaction_date, unlocked_dialogues, custom_nickname FROM character_affection")
    assert state == [(here, 62, 4, "shy", 18, "2026-12-14", '["ms_60"]', "昂晴")]
    assert await read("SELECT voice_profile_id, day, text FROM diary_entries ORDER BY day") == [
        (here, "2026-12-22", "昨天"), (here, "2026-12-23", "这台电脑上写的")]


async def test_older_backup_never_undoes_newer_memories_or_affection(computer, client):
    [shiori] = await computer("here", "澄川 栞")
    await execute("INSERT INTO user_memories (character_id, category, fact_key, fact_value, fulfilled_at, updated_at) "
                  "VALUES (?, 'promise', ?, ?, ?, ?)",
                  (shiori, "keep", "最新约定", "2026-12-14 10:00:00", "2026-12-14 10:00:00"),
                  (shiori, "upgrade", "旧版约定", None, "2026-12-10 08:00:00"))
    await execute("INSERT INTO character_affection (character_id, affection_score, affection_level, interaction_count, "
                  "unlocked_dialogues, custom_nickname) VALUES (?, 70, 4, 25, '[\"here\"]', '现昵称')", (shiori,))
    memories = [memory("keep", "旧约定", updated_at="2026-12-14 09:00:00"),
                memory("upgrade", "已完成", fulfilled_at="2026-12-14T20:00:00+08:00", updated_at="2026-12-14T12:00:00Z")]
    steps = [
        ({"memories": memories, "affection": [affection(40, 10, custom_nickname="旧昵称")]}, (1, 0),
         (70, 4, 25, '["here"]', "现昵称")),
        ({"affection": [affection(20, 10, unlocked_dialogues=["older", "here"])]}, (0, 1),
         (70, 4, 25, '["here", "older"]', "现昵称")),
        ({"affection": [affection(82, 25, unlocked_dialogues=["new"], last_interaction="2026-12-14 15:00:00")]}, (0, 1),
         (82, 5, 25, '["here", "older", "new"]', "现昵称")),
        ({"memories": [memory("nickname", "阿哲", updated_at="2026-12-15T12:00:00Z"), memory("tea", "红茶")]}, (2, 0),
         (82, 5, 25, '["here", "older", "new"]', "阿哲")),
        ({"memories": [memory("nickname", "小哲", updated_at="2026-12-16T12:00:00Z")], "affection": [affection(1, 1)]},
         (1, 1), (82, 5, 25, '["here", "older", "new"]', "小哲")),
    ]
    for index, (companion, restored, state) in enumerate(steps):
        answer = await restore(client, chat(f"s_import_{index}"), companion=companion)
        assert (answer["restored_memories"], answer["restored_affection"]) == restored, index
        assert await read("SELECT affection_score, affection_level, interaction_count, unlocked_dialogues, "
                          "custom_nickname FROM character_affection") == [state], index
    assert (await read("SELECT fact_value, fulfilled_at, updated_at FROM user_memories ORDER BY id"))[:2] == [
        ("最新约定", "2026-12-14 10:00:00", "2026-12-14 10:00:00"),
        ("已完成", "2026-12-14 12:00:00", "2026-12-14 12:00:00")]


async def test_damaged_companion_entries_are_skipped_and_the_rest_is_restored(computer, client):
    await computer("here", "澄川 栞", "Anna", "ANNA")
    memories = ["text", memory(""), memory("long", "x" * 201), memory("bool", confidence=True),
                memory("user", user_id=" "), memory("date", fulfilled_at="not-a-date"), memory("two", character="anna"),
                memory("fulfilled", fulfilled_at=5), memory("updated", updated_at="昨天"), memory("type", updated_at=5),
                memory("who", character=7),
                memory("ok", confidence=1.8), memory("exact", character="Anna", confidence=None)]
    bad = [{"score": True}, {"level": "x"}, {"interaction_count": -1}, {"custom_nickname": "长" * 65},
           {"custom_nickname": 5}, {"last_interaction": "昨天"}, {"last_interaction": 5}, {"current_emotion": 5},
           {"unlocked_dialogues": "x"}, {"character_name": None}, {"character_name": "anna"}, {"user_id": 7}]
    good = affection(250, 7, level=9, custom_nickname=" ", unlocked_dialogues=["a", 5, "a"])
    states = ["text", *({**affection(50, 3), **fields} for fields in bad), good]
    companion = {"version": 1, "memories": memories, "affection": states}
    answer = await restore(client, chat("s_import_mixed"), companion=companion)
    assert (answer["restored_memories"], answer["restored_affection"]) == (2, 1)
    assert await read("SELECT fact_key, confidence FROM user_memories ORDER BY id") == [("ok", 1.0), ("exact", 1.0)]
    assert await read("SELECT affection_score, affection_level, interaction_count, unlocked_dialogues, custom_nickname "
                      "FROM character_affection") == [(100, 5, 7, '["a"]', None)]
    # A file from a later version still brings its chats.
    answer = await restore(client, chat("s_import_future"), companion={"version": 99, "memories": [memory("future")]})
    assert (answer["restored_memories"], len(await read("SELECT id FROM user_memories"))) == (0, 2)
    assert "restored_memories" not in await restore(client, chat("s_import_before_companions"))


async def test_failed_import_changes_nothing(computer, client, monkeypatch):
    await computer("here", "澄川 栞")
    await restore(client, chat("s_import_existing"))
    everything = {"version": 1, "memories": [memory("k")], "affection": [affection(50, 5)]}
    await restore(client, chat("s_import_new"), chat("s_import_existing"), companion=everything, status=409)
    monkeypatch.setattr(chat_backup, "MAX_COMPANION_MEMORIES", 1)
    monkeypatch.setattr(chat_backup, "MAX_COMPANION_AFFECTION", 1)
    monkeypatch.setattr(chat_backup, "MAX_COMPANION_TEXT", 300)
    for companion in ("text", {"memories": [memory("a"), memory("b")]}, {"memories": [memory("a", "长" * 300)]},
                      {"affection": [affection(1, 1), affection(2, 2)]}):
        await restore(client, chat("s_import_new"), companion=companion, status=422)
    for sessions in ([chat("a/b")], [chat("s_import_twice"), chat("s_import_twice")], [chat("s_x", settings=[])]):
        await restore(client, *sessions, status=422)
    assert await read("SELECT id, (SELECT COUNT(*) FROM messages) FROM sessions") == [("s_import_existing", 1)]
    assert await read("SELECT id FROM user_memories UNION ALL SELECT id FROM character_affection") == []


async def test_backup_over_a_limit_is_refused_or_drops_the_oldest_memories_never_chats(computer, client, monkeypatch):
    first, second = await computer("here", "甲", "乙")
    voiced = line(0, "你好。", "はい。", audio={"status": "ready", "chunks": [
        {"index": i, "line": 0, "audio_url": f"/audio/{'x' * 80}{i}.wav", "sentence": "はい。"} for i in range(20)]})
    await execute("INSERT INTO sessions (id, channel, settings_json) VALUES (?, 'old', '{bad')", ("s_a",), ("s_b",))
    await execute("INSERT INTO messages (session_id, role, content_chinese, content_japanese, lines_json) "
                  "VALUES ('s_a', 'assistant', '你好。', 'はい。', ?)", (json.dumps([voiced]),), (None,))
    await execute("INSERT INTO user_memories (character_id, fact_key, fact_value, updated_at) VALUES (0, ?, 'v', ?)",
                  ("old", "2026-12-10 00:00:00"), ("new", "2026-12-14 00:00:00"))
    await execute("INSERT INTO character_affection (character_id, affection_score, updated_at) VALUES (?, 20, ?)",
                  (first, "2026-12-10 00:00:00"), (second, "2026-12-14 00:00:00"))
    # Stored audio is not part of the file, so it does not count.
    carried = 2 * len("你好。はい。") + len(json.dumps([line(0, "你好。", "はい。")], ensure_ascii=False))
    for name, fits in (("MAX_SESSIONS", 2), ("MAX_MESSAGES", 2), ("MAX_TEXT", carried)):
        with monkeypatch.context() as limit:
            limit.setattr(chat_backup, name, fits)
            assert len((await export(client))["sessions"]) == 2
            limit.setattr(chat_backup, name, fits - 1)
            refused = await client.get("/api/chat/export")
            assert refused.status_code == 413 and "data" in refused.json()["detail"], name
    for name, limit, memories, characters in (("MAX_COMPANION_MEMORIES", 1, ["new"], ["乙", "甲"]),
                                              ("MAX_COMPANION_AFFECTION", 1, ["new", "old"], ["乙"]),
                                              ("MAX_COMPANION_TEXT", 320, ["new"], [])):
        with monkeypatch.context() as patch:
            patch.setattr(chat_backup, name, limit)
            backup = await export(client)
        assert len(backup["sessions"]) == 2 and backup["companion"]["truncated"] is True
        assert [m["fact_key"] for m in backup["companion"]["memories"]] == memories
        assert [a["character_name"] for a in backup["companion"]["affection"]] == characters


async def test_chats_find_their_character_by_name_or_stay_unbound(computer, client):
    other, natsume, _, _ = await computer("new", "其他角色", "夏目", "Anna", "ANNA")
    names = {"s_import_same": "夏目", "s_import_none": "不存在", "s_import_two": "Anna", "s_import_default": "Default"}
    old = chat("s_mx1old_abc123", settings={"voiceProfileId": other})  # another install's id means nothing here
    answer = await restore(client, *(chat(key, name) for key, name in names.items()), old)
    assert answer["restored_sessions"] == [{"id": "s_import_same", "voice_profile_id": natsume}]
    bound = {row[0]: (row[1], json.loads(row[2])["voiceProfileId"])
             for row in await read("SELECT id, voice_profile_id, settings_json FROM sessions")}
    assert bound.pop("s_import_same") == (natsume, natsume)
    assert set(bound) == {*names, old["id"]} - {"s_import_same"} and set(bound.values()) == {(None, None)}

    # The name is kept until the character is installed or the chat is given another one.
    saved = {"id": "s_import_none", "voice_profile_id": None, "settings": {"temperature": 0.9, "voiceProfileId": None}}
    await client.post("/api/chat/sessions", json=saved)
    listed = {s["id"]: s for s in (await client.get("/api/chat/sessions")).json()["sessions"]}["s_import_none"]
    assert listed["settings"] == saved["settings"]
    kept = {s["id"]: s for s in (await export(client))["sessions"]}["s_import_none"]
    assert (kept["characterName"], kept["settings"]) == ("不存在", listed["settings"])
    await client.post("/api/chat/sessions", json={"id": "s_import_none", "voice_profile_id": natsume})
    async with get_db() as conn:
        assert await crud.delete_voice_profile(conn, natsume)
    assert "characterName" not in {s["id"]: s for s in (await export(client))["sessions"]}["s_import_none"]


async def test_shiori_chats_find_her_again_on_a_computer_that_never_started(computer, client):
    await computer("fresh")
    answer = await restore(client, chat("s_import_1", "澄川 栞"), companion={"affection": [affection(35, 4)]})
    [restored] = answer["restored_sessions"]
    assert answer["restored_affection"] == 1
    assert await read("SELECT id, package_id FROM voice_profiles") == [(restored["voice_profile_id"], "builtin_shiori")]


async def test_stars_travel_with_the_backup_and_find_their_kept_voice_again(computer, client):
    await computer("here")
    lines = json.dumps([line(0, "早安", "おはよう"), line(1, "一起走吧", "行こう")])
    await execute("INSERT INTO sessions(id, title) VALUES ('s_a', '约会')")
    await execute("INSERT INTO messages(id, session_id, role, content_chinese, created_at, lines_json) "
                  "VALUES (?, 's_a', 'assistant', '旧的', '2026-01-02 03:04:05', ?)", (5, lines), (6, None))
    await execute("INSERT INTO saved_lines(message_id, line_index, session_id, zh, ja, audio_file, said_at) "
                  "VALUES (5, 1, 's_a', '一起走吧', '行こう', 'kept.wav', '2026-01-02 03:04:05')")
    stars = "SELECT message_id, line_index, zh, audio_file FROM saved_lines ORDER BY message_id, line_index"
    backup = await export(client)
    assert backup["savedLines"] == [{"id": "m_5", "line": 1}]
    first, second = backup["sessions"][0]["messages"]
    starred = {"messages": [{**first, "starred": [1, 7]}, {**second, "starred": [-1]}]}
    # Next to the original the copy gets stars of its own, without a voice.
    answer = await restore(client, chat("s_import_copy", **starred))
    one, two = answer["message_ids"]["s_import_copy"]
    assert answer["restored_stars"] == 2
    assert await read(stars) == [(5, 1, "一起走吧", "kept.wav"), (one, 1, "一起走吧", ""), (two, -1, "旧的", "")]
    # A chat deleted here takes its old star, voice included.
    await execute("DELETE FROM messages")
    await execute("DELETE FROM saved_lines WHERE message_id > 5")
    one, two = (await restore(client, chat("s_import_again", **starred)))["message_ids"]["s_import_again"]
    assert await read(stars) == [(one, 1, "一起走吧", "kept.wav"), (two, -1, "旧的", "")]


@pytest.mark.parametrize("key,bad,good", [
    ("advPlayerName", ["", "  ", "\ufeff", 17, "人" * 401], ["旅行者"]), ("advPrimaryLanguage", ["en"], ["ja", "zh"]),
    ("advWindowOpacity", [-1, 101, True, 1.5, "45"], [0, 100, 75.0]), ("advAutoBaseMs", [6001], [6000]),
    ("advInterruptVoice", [1, "false"], [True]), ("advBgTime", ["dawn", None], ["auto", "night"]),
    ("advWeather", ["hail", None], ["none", "snow"]),
    ("advOutfit", ["../other", None, "a/b", "a\nb", ".", "   "], ["", "uniform 2"]),
    ("advBackground", ["cafe", "a/b/c", "../b", "咖啡店/b", "cafe/", None], ["", "none", "A_-09/a"]),
    ("advEnabled", [True], []), ("advReplyFormat", ["legacy"], []),
    ("advSubtitleLanguage", ["en", "zh"], ["ja", "none"]),
])
def test_import_drops_only_settings_the_page_cannot_use(key, bad, good):
    kept = {"temperature": 0.7, "custom": {"keep": True}}

    def imported(value):
        return ImportedSession(id="s_import_check", title="check", messages=[], settings={key: value, **kept}).settings

    assert [value for value in bad if imported(value) != kept] == []
    assert [value for value in good if imported(value) != {key: value, **kept}] == []
