"""「日记」: a character writes about the newest day of chatting, and can read it aloud."""

from datetime import date

import pytest

from galgame2voice.database.session import get_db
from galgame2voice.routers import chat as chat_router
from galgame2voice.routers import diary as diary_router
from galgame2voice.services import diary as diary_service
from galgame2voice.services import pictures
from galgame2voice.services.chat_pipelines.diary_recall import pick_entries
from galgame2voice.services.diary import clean_diary
from galgame2voice.services.pictures import PICTURE_ONLY
from tests.companion_support import ScriptedModel, add_chat, add_voice, browser, service_with, system_prompt


@pytest.mark.parametrize(("answer", "entry"), [
    ("你说今天很累。\n\n其实我也是。", "你说今天很累。\n其实我也是。"),
    ("```\n**12月23日 星期三 晴**\n你来了。\n```", "你来了。"), ("【日记】\n你来了。", "你来了。"),
    # A first sentence that only mentions a day is part of the entry.
    ("12月23日是你的生日，我记得。\n蛋糕很甜。", "12月23日是你的生日，我记得。\n蛋糕很甜。"),
    ('{"lines": [{"zh": "你来了。"}]}', ""), ("  \n", ""),
])
def test_only_the_entry_is_kept(answer, entry):
    assert clean_diary(answer) == entry


@pytest.fixture
async def client(temp_db_path, monkeypatch):
    model = ScriptedModel("你说今天很累。\n\n其实我也想多陪你一会儿。")
    monkeypatch.setattr(chat_router, "_explicit_chat_service", service_with(model, temp_db_path))
    async with get_db(temp_db_path) as conn:
        shiori, other = [await add_voice(conn, name, f"{name}的人设") for name in ("栞", "菲莉")]
    async with browser(diary_router.router) as http:
        async def say(at, *said, chat="a", who=shiori, **more):
            async with get_db(temp_db_path) as conn:
                await add_chat(conn, chat, who, *said, at=f"2026-12-{at}:00", **more)

        where = {"session_id": "a", "voice_profile_id": shiori, "utc_offset_minutes": 480}

        async def read(**more):
            return (await http.get("/api/diary", params=where | more)).json()

        http.model, http.db, http.shiori, http.other = model, temp_db_path, shiori, other
        http.say, http.read = say, read
        http.write = lambda: http.post("/api/diary", json=where)
        yield http


async def test_an_entry_covers_the_newest_day_of_every_chat_with_the_character(client):
    await client.say("21 10:00", "前天的话", "嗯")
    await client.say("22 10:00", "昨天很忙", "嗯", PICTURE_ONLY)
    await client.say("22 19:30", "半夜睡不着", chat="b")  # 03:30 in Beijing still belongs to the evening before
    await client.say("22 12:00", "和别人说的话", chat="c", who=client.other)
    before = await client.read()
    assert (before["character_name"], before["entries"], before["writable_day"]) == ("栞", [], "2026-12-22")
    async with get_db(client.db) as conn:
        await conn.execute(
            "UPDATE messages SET picture = 'a.png' WHERE content_chinese IN ('昨天很忙', ?)", (PICTURE_ONLY,))
        await conn.commit()

    written = await client.write()
    assert (written.status_code, written.json()["day"], written.json()["text"]) == (
        200, "2026-12-22", "你说今天很累。\n其实我也想多陪你一会儿。")
    asked = client.model.asked[1].content
    assert f"对方：（这句话当时附了一张照片）昨天很忙\n栞：嗯\n对方：{PICTURE_ONLY}" in asked
    assert asked.index("昨天很忙") < asked.index("半夜睡不着")
    assert "不要猜对方的性别" in client.model.asked[0].content
    assert "栞的人设" in asked and "前天的话" not in asked and "和别人说的话" not in asked
    after = await client.read()
    assert [entry["day"] for entry in after["entries"]] == ["2026-12-22"]
    assert (after["last_day"], after["writable_day"]) == ("2026-12-22", None)
    assert (await client.read(voice_profile_id=client.other))["entries"] == []


async def test_writing_again_replaces_that_day_and_a_new_day_adds_one(client):
    await client.say("21 10:00", "第一天", settings='{"advPlayerName": "小雨"}')
    await client.write()
    assert "小雨：第一天" in client.model.asked[1].content and "对方叫小雨" in client.model.asked[0].content
    client.model.reply = "重写的一篇。"
    await client.write()
    assert [entry["text"] for entry in (await client.read())["entries"]] == ["重写的一篇。"]
    await client.say("22 10:00", "第二天")
    client.model.reply = "新的一天。"
    await client.write()
    assert "重写的一篇。" in client.model.asked[1].content
    assert [entry["text"] for entry in (await client.read())["entries"]] == ["新的一天。", "重写的一篇。"]

    assert (await client.delete(f"/api/diary/{client.shiori}/2026-12-22")).status_code == 200
    left = await client.read()
    assert ([entry["day"] for entry in left["entries"]], left["writable_day"]) == (["2026-12-21"], "2026-12-22")
    # More said after an entry can be written in.
    async with get_db(client.db) as conn:
        await conn.execute("DELETE FROM messages WHERE content_chinese = '第二天'")
        await conn.execute("UPDATE diary_entries SET written_at = '2026-12-21 09:00:00'")
        await conn.commit()
    assert (await client.read())["writable_day"] == "2026-12-21"


async def test_a_long_day_keeps_its_start_and_its_end(client):
    await client.say("21 10:00", *[f"第{place}句" for place in range(120)])
    await client.write()
    asked = client.model.asked[1].content
    assert asked.index("第0句") < asked.index("这里省略") < asked.index("第119句") and "第40句" not in asked


async def test_a_failure_keeps_the_old_entry_and_says_what_to_do(client):
    nothing = await client.write()
    assert (nothing.status_code, nothing.json()["detail"]) == (409, "还没有聊过天，先聊几句再来写日记。")
    await client.say("21 10:00", "在吗")
    await client.write()
    client.model.reply = "{}"
    assert (await client.write()).status_code == 502
    client.model.reply = RuntimeError("Error code: 401 - invalid api key sk-secret")
    refused = await client.write()
    assert refused.status_code == 502 and "密钥" in refused.json()["detail"] and "sk-secret" not in refused.text
    assert len((await client.read())["entries"]) == 1


async def test_an_entry_is_put_into_japanese_once_and_again_after_a_rewrite(client, monkeypatch):
    await client.say("21 10:00", "在吗")
    await client.write()
    where = f"/api/diary/{client.shiori}/2026-12-21/reading"
    client.model.reply = "```\nshy|疲れてたね。\n【happy】｜またね。\nweird|いい日だった。\n你今天很累。\nおやすみ。\n```"
    first = await client.post(where)
    assert first.status_code == 200 and [(line["emotion"], line["ja"]) for line in first.json()["lines"]] == [
        ("shy", "疲れてたね。"), ("happy", "またね。"), ("gentle", "いい日だった。"), ("gentle", "おやすみ。")]
    assert "你说今天很累。" in client.model.asked[1].content and "栞的人设" in client.model.asked[1].content
    client.model.reply = RuntimeError("must not be asked again")
    assert (await client.post(where)).json() == first.json()

    async with get_db(client.db) as conn:
        await conn.execute("UPDATE voice_profiles SET voice_lang = 'zh'")
        await conn.commit()
    own = (await client.post(where)).json()["lines"]
    assert [line["ja"] for line in own][:1] == ["你说今天很累。"], "voiced in Chinese, it reads the entry itself"
    async with get_db(client.db) as conn:
        await conn.execute("UPDATE voice_profiles SET voice_lang = 'ja'")
        await conn.commit()

    client.model.reply = "重写的一篇。"
    await client.write()
    failed = await client.post(where)
    assert (failed.status_code, failed.json()["detail"]) == (502, "这次没准备好要念的话，再点一次试试。")
    assert (await client.post(f"/api/diary/{client.shiori}/2020-01-01/reading")).status_code == 404
    monkeypatch.setattr(diary_service, "is_text_only_profile", lambda _profile: True)
    client.model.asked = []
    silent = await client.post(where)
    assert (silent.status_code, silent.json()["detail"], client.model.asked) == (409, "「栞」没有语音，不能念日记。", [])


async def test_an_entry_carries_the_pictures_of_its_day(client, tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "picture_folder", lambda: tmp_path)
    here = [f"{letter * 32}.jpg" for letter in "abcdef"]
    for name in here:
        (tmp_path / name).write_bytes(b"x")
    await client.say("21 10:00", here[5])
    await client.say("22 10:00", "0" * 32 + ".jpg", "嗯", here[0], "嗯", here[0], *[x for name in here[1:5] for x in ("嗯", name)])
    async with get_db(client.db) as conn:
        await conn.execute("UPDATE messages SET picture = content_chinese WHERE role = 'user'")
        await conn.commit()
    await client.write()
    assert [(entry["day"], entry["pictures"]) for entry in (await client.read())["entries"]] == [("2026-12-22", here[:4])]


@pytest.mark.parametrize(("said", "days"), [
    ("我偷看了你的日记", [23]), ("你昨天的日记写得真好", [23]), ("前天的日记是真的吗", [22, 23]),
    ("12月2日的日记呢", [2, 23]), ("2月2日的日记呢", [23]), ("日记里那只橘猫后来呢", [2, 23]),
])
def test_the_newest_entry_and_the_one_meant_are_recalled(said, days):
    entries = [("2026-12-23", "今天一起看了烟花。"), ("2026-12-22", "你说考试很累。"), ("2026-12-02", "那只橘猫真胖。")]
    assert [day.day for day, _ in pick_entries(entries, said, date(2026, 12, 24))] == days


async def test_the_character_knows_its_diary_only_while_it_is_talked_about(client):
    async with get_db(client.db) as conn:
        for voice, text in ((client.shiori, "其实很想你。\n【秘密】"), (client.other, "别人的心事。")):
            await conn.execute(
                "INSERT INTO diary_entries(voice_profile_id, day, character_name, text, written_at)"
                " VALUES(?, '2026-12-22', '', ?, '')", (voice, text))
        await add_chat(conn, "a", client.shiori)
        await add_chat(conn, "qq", client.shiori, channel="qq")
        asked = await system_prompt(client.db, conn, "a", "我看了你的日记")
        assert "【你写过的日记】" in asked and "12月22日：其实很想你。 「秘密」" in asked and "别人的心事" not in asked
        assert "【你写过的日记】" not in await system_prompt(client.db, conn, "a", "今天吃什么")
        assert "【你写过的日记】" not in await system_prompt(client.db, conn, "a", "我看了你的日记", cloud=False)
        assert "【你写过的日记】" not in await system_prompt(client.db, conn, "qq", "我看了你的日记")
        await add_chat(conn, "a", client.shiori, "我看了你的日记", "啊……你看了？")
        assert "【你写过的日记】" in await system_prompt(client.db, conn, "a", "真的吗")
