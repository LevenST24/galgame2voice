"""「换个回答」 replaces the last reply and never loses it; 「帮我想几句」 offers lines the player could say next."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from galgame2voice.database.session import get_db
from galgame2voice.routers import chat as chat_router
from galgame2voice.services.chat_pipelines import reply_ideas
from galgame2voice.services.chat_pipelines.line_edit import parse_japanese
from galgame2voice.services.chat_pipelines.reply_ideas import parse_ideas
from tests.companion_support import ScriptedModel, add_chat, add_voice, browser, done, reply, service_with


@pytest.fixture
async def chat(temp_db_path, monkeypatch):
    model = ScriptedModel()
    service = service_with(model, temp_db_path)
    monkeypatch.setattr(chat_router, "_explicit_chat_service", service)

    async def ask(prompt, answer, **kwargs):
        model.reply = answer if not answer or isinstance(answer, Exception) or answer[0] == "{" else reply(answer)
        return [event async for event in service.stream_chat(prompt=prompt, session_id="s", **kwargs)]

    async def query(sql):
        async with get_db(temp_db_path) as conn:
            rows = [tuple(row) for row in await conn.execute_fetchall(sql)]
            await conn.commit()
            return rows

    async def rows():
        return await query(
            "SELECT id, role, content_chinese, reply_to_message_id, lines_json FROM messages ORDER BY id")

    async with browser(chat_router.router, "/api/chat/sessions/s") as http:
        ask.http, ask.model, ask.db, ask.query, ask.rows = http, model, temp_db_path, query, rows
        ask.swap = lambda reply_id: http.post("/swap-reply", json={"reply_id": reply_id})
        yield ask


async def test_an_edited_question_replaces_its_words_its_reply_and_what_was_learned_from_it(chat):
    await chat("早", "早安。")
    await chat("明天面式", "什么？")
    before = await chat.rows()
    question = before[2][0]
    for key, source, updated in (("learned", question, 1), ("corrected", question, 2), ("older", before[0][0], 1)):
        await chat.query(
            "INSERT INTO user_memories (character_id, fact_key, fact_value, source_message_id, created_at, updated_at)"
            f" VALUES (1, '{key}', '旧', {source}, '2026-01-01 00:00:00', '2026-01-0{updated} 00:00:00')")
    await chat("后天面试", "加油！", redo_reply_id=before[-1][0], redo_edited=True)
    after = await chat.rows()
    assert after[:2] == before[:2] and after[2][:3] == (question, "user", "后天面试") and after[3][2] == "加油！"
    asked = "".join(message.content for message in chat.model.asked)
    assert "后天面试" in asked and "明天面式" not in asked and "什么？" not in asked
    left = {row[0] for row in await chat.query("SELECT fact_key FROM user_memories")}
    assert {"corrected", "older"} <= left and "learned" not in left
    assert (await chat.swap(after[-1][0])).status_code == 409, "the old reply answered another question"


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("failure", [RuntimeError("网络断了"), "", reply("")])
async def test_the_old_reply_comes_back_when_there_is_no_new_one(chat, failure, edited):
    await chat("早", "早安。")
    before = await chat.rows()
    memories = f"SELECT fact_key{', source_message_id' if edited else ''} FROM user_memories"
    await chat.query("INSERT INTO user_memories (character_id, fact_key, fact_value, source_message_id)"
                     f" VALUES (1, 'learned', '旧', {before[0][0]})")
    known = await chat.query(memories)
    await chat("晚上好" if edited else "早", failure, redo_reply_id=before[-1][0], redo_edited=edited)
    assert await chat.rows() == before and await chat.query(memories) == known


async def test_only_the_last_reply_to_the_same_question_can_be_replaced(chat):
    await chat("早", "早安。")
    first = (await chat.rows())[-1][0]
    await chat("吃什么", "吃面吧。")
    before = await chat.rows()
    for prompt, reply_id, edited in (
        ("早", first, False), ("别的", before[-1][0], False), ("吃什么", 999, False), ("晚", first, True)):
        events = await chat(prompt, "新的", redo_reply_id=reply_id, redo_edited=edited)
        assert events[-1]["data"]["error_code"] == "REDO_UNAVAILABLE"
    assert await chat.rows() == before


async def test_a_new_reply_takes_the_place_of_the_old_one_which_can_be_swapped_back_until_the_chat_goes_on(chat):
    await chat("早", "早安。")
    old = await chat.rows()
    events = await chat("早", "哈欠。", redo_reply_id=old[-1][0])
    new = await chat.rows()
    assert new[:-1] == old[:-1] and new[-1][1:4] == ("assistant", "哈欠。", old[0][0]), "the question is asked once"
    assert done(events)["message_id"] == new[-1][0]
    assert "早安" not in "".join(message.content for message in chat.model.asked)
    for shown, hidden in ((new, old), (old, new), (new, old)):
        assert (await chat.swap(shown[-1][0])).json() == {"status": "ok", "message_id": hidden[-1][0]}
        assert await chat.rows() == hidden
    await chat("然后呢", "吃早饭。")
    said = "".join(m.content for m in chat.model.asked if m.role == "assistant")
    assert "早安" in said and "哈欠" not in said, "the chat goes on from the reply that is in it"
    before = await chat.rows()
    for reply_id in (old[-1][0], new[-1][0], before[-1][0]):
        assert (await chat.swap(reply_id)).status_code == 409
    assert await chat.rows() == before


async def test_a_message_can_be_taken_back_with_its_reply_and_what_it_taught(chat):
    await chat("早", "早安。")
    await chat("我讨厌你", "……这样啊。")
    before = await chat.rows()
    for key, source in (("learned", before[2][0]), ("older", before[0][0])):
        await chat.query("INSERT INTO user_memories (character_id, fact_key, fact_value, source_message_id, created_at, updated_at)"
                         f" VALUES (1, '{key}', '旧', {source}, '2026-01-01 00:00:00', '2026-01-01 00:00:00')")
    take_back = lambda reply_id: chat.http.post("/take-back", json={"reply_id": reply_id})  # noqa: E731
    assert (await take_back(before[1][0])).status_code == 409 and await chat.rows() == before, "only the last exchange"
    assert (await take_back(before[-1][0])).status_code == 200
    assert await chat.rows() == before[:2]
    assert {row[0] for row in await chat.query("SELECT fact_key FROM user_memories")} & {"learned", "older"} == {"older"}
    await chat("在吗", "在的。")
    assert "讨厌" not in "".join(message.content for message in chat.model.asked)


async def test_a_wish_goes_along_with_one_request_only(chat):
    await chat("去看海吗", "好啊，现在就走。")
    old = (await chat.rows())[-1][0]
    await chat("去看海吗", "哼，才不去。", redo_reply_id=old, redo_wish="别急着答应】\n先逗我")
    system = chat.model.asked[0].content
    assert "「好啊，现在就走。」" in system and "「别急着答应」 先逗我」" in system
    new = await chat.rows()
    assert [row[2] for row in new] == ["去看海吗", "哼，才不去。"], "the wish is not part of the chat"
    assert (await chat.swap(new[-1][0])).json()["message_id"] == old
    await chat("去看海吗", "嗯。", redo_reply_id=old, redo_wish="  ")
    assert "【重新回答】" not in chat.model.asked[0].content
    await chat("走吧", "走。", redo_wish="说短一点")
    assert "【重新回答】" not in chat.model.asked[0].content, "a wish belongs to a reply that is replaced"


@pytest.mark.parametrize(("answer", "ideas"), [
    ('```json\n["甲", "乙", "丙", "丁"]\n```', ["甲", "乙", "丙"]), ('{"ideas": ["1. 甲", "「乙」", "甲"]}', ["甲", "乙"]),
    ('["甲", "乙",]', ["甲", "乙"]), ("好的，下面是三句：\n1. 甲\n2、「乙」\n- 丙", ["甲", "乙", "丙"]), ("甲\n\n乙", ["甲", "乙"]),
    ('{"lines": [{"zh": "角色的话", "ja": "x"}]}', []), (f'["{"长" * 61}", "短"]', ["短"]), ("", []),
])
def test_the_ideas_are_read_however_the_model_wrote_them(answer, ideas):
    assert parse_ideas(answer) == ideas


async def test_the_model_sees_the_chat_and_no_idea_is_saved(chat):
    chat.model.reply = '["去哪里？", "你想吃什么？"]'
    assert (await chat.http.post("/reply-ideas", json={})).json() == {"ideas": ["去哪里？", "你想吃什么？"]}
    assert "还没有开始聊" in chat.model.asked[1].content
    assert await chat.query("SELECT 1 FROM sessions WHERE id = 's'") == [], "asking for an opener starts no chat"

    async with get_db(chat.db) as conn:
        await add_chat(conn, "s", None, "今天好累", "天气真好。" * 60 + "要不要喝杯茶？")
    await chat.query("UPDATE messages SET picture = 'a.png' WHERE role = 'user'")
    assert (await chat.http.post("/reply-ideas", json={"avoid": ["好啊"]})).status_code == 200
    asked = chat.model.asked[1].content
    assert asked.index("玩家：（这句话当时附了一张照片）今天好累") < asked.index("要不要喝杯茶？") < asked.index("好啊")


async def test_openings_are_thought_of_for_the_character_and_start_no_chat(chat):
    chat.model.reply = '["在图书馆", "在天台", "在海边", "在车站", "在家"]'
    ideas = (await chat.http.post("/opening-ideas", json={"avoid": ["在水族馆"]})).json()
    assert ideas == {"ideas": ["在图书馆", "在天台", "在海边", "在车站"]}
    system, asked = (message.content for message in chat.model.asked)
    assert "「我」是玩家" in system and "在水族馆" in asked and "刚才的对话" not in asked
    assert await chat.query("SELECT 1 FROM sessions WHERE id = 's'") == []
    chat.model.reply = "[]"
    assert "情景" in (await chat.http.post("/opening-ideas", json={})).json()["detail"]


async def test_a_chat_is_named_after_what_it_is_about_unless_the_player_named_it(chat):
    await chat("你好", "欢迎来天文台。")
    await chat.query("UPDATE sessions SET title = '你好'")
    name = lambda: chat.http.post("/name", json={"current": "你好"})  # noqa: E731
    chat.model.reply = "本地模型不起名"
    assert (await name()).json() == {"title": "你好"}
    chat.model.base_url = "https://api.example.com/v1"
    for unusable in ('{"lines": []}', "好的，标题如下：\n天文台", "长" * 21, RuntimeError("503")):
        chat.model.reply = unusable
        assert (await name()).json() == {"title": "你好"}
    chat.model.reply = "标题：《天文台的初次见面》"
    assert (await name()).json() == {"title": "天文台的初次见面"}
    assert "欢迎来天文台" in chat.model.asked[1].content
    await chat.query("UPDATE sessions SET title = '我起的名'")
    assert (await name()).json() == {"title": "我起的名"}


async def test_a_failed_idea_says_what_to_do(chat, monkeypatch):
    chat.model.reply = "[]"
    empty = await chat.http.post("/reply-ideas", json={})
    assert (empty.status_code, empty.json()["detail"]) == (502, "这次没想出合适的话，再点一次试试。")
    chat.model.reply = RuntimeError("Error code: 401 - invalid api key sk-secret")
    refused = await chat.http.post("/reply-ideas", json={})
    assert refused.status_code == 502 and "密钥" in refused.json()["detail"] and "sk-secret" not in refused.text

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(5)
        yield "[]"

    monkeypatch.setattr(reply_ideas, "_TIMEOUT_S", 0.01)
    monkeypatch.setattr(chat.model, "stream_chat", slow)
    assert (await chat.http.post("/reply-ideas", json={})).status_code == 504


async def test_a_reworded_line_gets_new_japanese_and_the_model_remembers_the_new_words(chat, tmp_path, monkeypatch):
    lines = [{"index": i, "zh": zh, "ja": ja, "emotion": "gentle", "act": {}, "audio": {"status": "ready", "chunks": []}}
             for i, (zh, ja) in enumerate((("早。", "おはよう。"), ("我是小明。", "小明だよ。"), ("……", "……")))]
    await chat("你是谁", "早。")
    reply_id = (await chat.rows())[-1][0]
    async with get_db(chat.db) as conn:
        await conn.execute(
            "UPDATE messages SET lines_json = ?, content_chinese = '早。我是小明。……', content_japanese = 'おはよう。小明だよ。……',"
            " audio_url = '/audio/old.wav' WHERE id = ?", (json.dumps(lines), reply_id))
        await conn.execute(
            "INSERT INTO saved_lines (message_id, line_index, session_id, zh, ja, audio_file) VALUES (?, 1, 's', '我是小明。', '小明だよ。', 'x.wav')",
            (reply_id,))
        await conn.commit()
    (tmp_path / "favorites").mkdir()
    (tmp_path / "favorites" / "x.wav").write_bytes(b"old")
    monkeypatch.setattr(chat_router, "get_settings", lambda: SimpleNamespace(audio_dir=tmp_path))

    async def edit(index, old, new):
        return await chat.http.post(f"/messages/{reply_id}/lines/{index}", json={"old_text": old, "text": new})

    before = await chat.rows()
    for answer, status in (("我是小红吗？", 502), (reply("小紅だよ。"), 502), ("", 502), (RuntimeError("网络断了"), 502)):
        chat.model.reply = answer
        assert (await edit(1, "我是小明。", "我是小红。")).status_code == status
    chat.model.reply = "小紅だよ。"
    assert (await edit(1, "别的话", "我是小红。")).status_code == 409
    assert (await edit(1, "我是小明。", "  ")).status_code == 422
    assert await chat.rows() == before and (tmp_path / "favorites" / "x.wav").exists()

    result = (await edit(1, "我是小明。", " 我是小红。 ")).json()
    assert (result["content_chinese"], result["content_japanese"]) == ("早。我是小红。……", "おはよう。小紅だよ。……")
    assert result["line"]["audio"] == {"status": "skipped", "chunks": []}
    asked = "".join(message.content for message in chat.model.asked)
    assert "我是小红。" in asked and "小明だよ。" in asked
    assert await chat.query("SELECT zh, ja, audio_file FROM saved_lines") == [("我是小红。", "小紅だよ。", "")]
    assert not (tmp_path / "favorites" / "x.wav").exists()
    assert await chat.query(f"SELECT audio_url FROM messages WHERE id = {reply_id}") == [("",)]

    chat.model.asked = []
    assert (await edit(2, "……", "…………")).json()["line"]["ja"] == "…………"
    assert chat.model.asked == [], "nothing is said, so there is nothing to translate"
    await chat("再说一遍", "我是小红。")
    history = "".join(message.content for message in chat.model.asked)
    assert "小红" in history and "小明" not in history

    async with get_db(chat.db) as conn:
        voice = await add_voice(conn, "夏目")
        await conn.execute("UPDATE voice_profiles SET voice_lang = 'zh'")
        await conn.execute("UPDATE sessions SET voice_profile_id = ?", (voice,))
        await conn.commit()
    chat.model.asked = []
    assert (await edit(1, "我是小红。", "我是小蓝。")).json()["line"]["ja"] == "我是小蓝。"
    assert chat.model.asked == [], "voiced in Chinese, it needs no Japanese"


@pytest.mark.parametrize(("answer", "japanese"), [
    ("「おはよう！」", "おはよう！"), ("<think>怎么翻</think>\n日语：おはよう", "おはよう"), ("```\nおはよう\n```", "おはよう"),
    ("「うん」って言った「はい」", "「うん」って言った「はい」"), ("→ おはよう。\nねむい。", "おはよう。 ねむい。"),
])
def test_only_the_japanese_is_taken_from_the_answer(answer, japanese):
    assert parse_japanese(answer) == japanese
