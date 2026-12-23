"""「日记」: a character writes about the newest day of chatting."""

import json
from datetime import date, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from galgame2voice.adapters.base import BaseLLMAdapter, TestResult
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.routers import chat as chat_router
from galgame2voice.routers import diary as diary_router
from galgame2voice.services import diary as diary_service
from galgame2voice.services import pictures
from galgame2voice.services.chat_pipelines.story_clock import parse_said_at
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.diary import build_diary_messages, clean_diary, day_of, parse_reading
from galgame2voice.services.pictures import PICTURE_ONLY

BEIJING = 480


class _Model(BaseLLMAdapter):
    def __init__(self) -> None:
        super().__init__(api_key="k", base_url="http://127.0.0.1:1")
        self.answer: str | Exception = "你说今天很累。\n\n其实我也想多陪你一会儿。"
        self.asked: list = []

    async def stream_chat(self, messages, model, temperature=1.0, **kwargs):
        self.asked = list(messages)
        if isinstance(self.answer, Exception):
            raise self.answer
        yield self.answer

    async def test_connection(self, model=None):
        return TestResult(success=True, message="ok")

    async def list_models(self):
        return ["m"]


@pytest.mark.parametrize(
    ("answer", "entry"),
    [
        ("你说今天很累。\n\n其实我也是。", "你说今天很累。\n其实我也是。"),
        ("```\n**12月23日 星期三 晴**\n你来了。\n```", "你来了。"),
        ("【日记】\n你来了。", "你来了。"),
        # A first sentence that only mentions a day is part of the entry.
        ("12月23日是你的生日，我记得。\n蛋糕很甜。", "12月23日是你的生日，我记得。\n蛋糕很甜。"),
        ('{"lines": [{"zh": "你来了。"}]}', ""),
        ("  \n", ""),
    ],
)
def test_only_the_entry_is_kept(answer, entry):
    assert clean_diary(answer) == entry


def test_a_night_chat_belongs_to_the_evening_before():
    beijing = timezone(timedelta(hours=8))
    assert day_of(parse_said_at("2026-12-23 17:30:00"), beijing) == date(2026, 12, 23)  # 01:30 on the 24th
    assert day_of(parse_said_at("2026-12-23 20:30:00"), beijing) == date(2026, 12, 24)  # 04:30


def test_the_player_is_named_only_when_they_gave_a_name():
    def asked(name):
        return "\n".join(m.content for m in build_diary_messages("栞", "", [("user", "在吗")], name))

    assert "小雨：在吗" in asked("小雨") and "对方叫小雨" in asked("小雨")
    assert "对方：在吗" in asked("我") and "不要猜对方的性别" in asked("我")


@pytest.fixture
async def client(temp_db_path, monkeypatch):
    model, service = _Model(), ChatService(db_path=temp_db_path)

    async def adapter(**_):
        return model, "m", "custom"

    service._get_active_llm_adapter = adapter
    monkeypatch.setattr(chat_router, "_explicit_chat_service", service)
    app = FastAPI()
    app.include_router(diary_router.router)
    async with get_db(temp_db_path) as conn:
        for name in ("栞", "菲莉"):
            await conn.execute(
                "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, system_prompt) "
                "VALUES (?, 'a.ckpt', 'a.pth', 'a.wav', 'テスト', ?)",
                (name, f"{name}的人设"),
            )
        async with conn.execute("SELECT id FROM voice_profiles WHERE name = '栞'") as cursor:
            shiori = (await cursor.fetchone())[0]
        async with conn.execute("SELECT id FROM voice_profiles WHERE name = '菲莉'") as cursor:
            other = (await cursor.fetchone())[0]
        await conn.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        http.model, http.db, http.shiori, http.other = model, temp_db_path, shiori, other

        async def say(session, profile, said_at, user, reply="嗯。"):
            async with get_db(temp_db_path) as conn:
                await crud.get_or_create_session(conn, session)
                await conn.execute("UPDATE sessions SET voice_profile_id = ? WHERE id = ?", (profile, session))
                for role, text in (("user", user), ("assistant", reply)):
                    await conn.execute(
                        "INSERT INTO messages (session_id, role, content_chinese, created_at) VALUES (?, ?, ?, ?)",
                        (session, role, text, said_at),
                    )
                await conn.commit()

        where = {"session_id": "a", "voice_profile_id": shiori, "utc_offset_minutes": BEIJING}
        http.say = say
        http.read = lambda **more: http.get("/api/diary", params=where | more)
        http.write = lambda **more: http.post("/api/diary", json=where | more)
        yield http


async def test_an_entry_covers_the_newest_day_of_every_chat_with_the_character(client):
    await client.say("a", client.shiori, "2026-12-21 10:00:00", "前天的话")
    await client.say("a", client.shiori, "2026-12-22 10:00:00", "昨天很忙")
    await client.say("b", client.shiori, "2026-12-22 17:00:00", "半夜睡不着")  # 01:00 in Beijing
    await client.say("c", client.other, "2026-12-22 12:00:00", "和别人说的话")
    before = (await client.read()).json()
    assert (before["character_name"], before["entries"], before["writable_day"]) == ("栞", [], "2026-12-22")

    done = await client.write()
    assert done.status_code == 200
    assert (done.json()["day"], done.json()["text"]) == ("2026-12-22", "你说今天很累。\n其实我也想多陪你一会儿。")
    asked = client.model.asked[1].content
    assert asked.index("昨天很忙") < asked.index("半夜睡不着")
    assert "栞的人设" in asked and "前天的话" not in asked and "和别人说的话" not in asked

    after = (await client.read()).json()
    assert [entry["day"] for entry in after["entries"]] == ["2026-12-22"] and (after["last_day"], after["writable_day"]) == ("2026-12-22", None)
    assert (await client.read(voice_profile_id=client.other)).json()["entries"] == []


async def test_a_picture_shown_that_day_is_mentioned(client):
    await client.say("a", client.shiori, "2026-12-22 10:00:00", "好看吗")
    await client.say("a", client.shiori, "2026-12-22 10:01:00", PICTURE_ONLY)
    async with get_db(client.db) as conn:
        await conn.execute("UPDATE messages SET picture = 'a.png' WHERE role = 'user'")
        await conn.commit()
    await client.write()
    asked = client.model.asked[1].content
    assert "对方：（这句话当时附了一张照片）好看吗" in asked and f"对方：{PICTURE_ONLY}" in asked


async def test_an_entry_carries_the_pictures_of_its_day(client, tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "picture_folder", lambda: tmp_path)
    here = [f"{letter * 32}.jpg" for letter in "abcdef"]
    for name in here:
        (tmp_path / name).write_bytes(b"x")
    shown = [("2026-12-21 10:00:00", here[5]), *(("2026-12-22 10:00:00", name) for name in ["0" * 32 + ".jpg", here[0], *here[:5]])]
    for said_at, name in shown:
        await client.say("a", client.shiori, said_at, PICTURE_ONLY)
        async with get_db(client.db) as conn:
            await conn.execute("UPDATE messages SET picture = ? WHERE id = (SELECT MAX(id) FROM messages WHERE role = 'user')", (name,))
            await conn.commit()
    await client.write()
    entries = (await client.read()).json()["entries"]
    assert [(entry["day"], entry["pictures"]) for entry in entries] == [("2026-12-22", here[:4])]


async def test_writing_again_replaces_that_day_and_a_new_day_adds_one(client):
    await client.say("a", client.shiori, "2026-12-21 10:00:00", "第一天")
    await client.write()
    client.model.answer = "重写的一篇。"
    await client.write()
    assert [entry["text"] for entry in (await client.read()).json()["entries"]] == ["重写的一篇。"]
    await client.say("a", client.shiori, "2026-12-22 10:00:00", "第二天")
    client.model.answer = "新的一天。"
    await client.write()
    assert "重写的一篇。" in client.model.asked[1].content
    assert [entry["text"] for entry in (await client.read()).json()["entries"]] == ["新的一天。", "重写的一篇。"]

    assert (await client.delete(f"/api/diary/{client.shiori}/2026-12-22")).status_code == 200
    left = (await client.read()).json()
    assert ([entry["day"] for entry in left["entries"]], left["writable_day"]) == (["2026-12-21"], "2026-12-22")


async def test_more_chat_after_the_entry_can_be_written_in(client):
    await client.say("a", client.shiori, "2099-12-21 10:00:00", "写完以后又说的话")
    async with get_db(client.db) as conn:
        await conn.execute(
            "INSERT INTO diary_entries (voice_profile_id, day, text, written_at) VALUES (?, '2099-12-21', '旧的', '2099-12-21 09:00:00')",
            (client.shiori,),
        )
        await conn.commit()
    assert (await client.read()).json()["writable_day"] == "2099-12-21"


async def test_a_long_day_keeps_its_start_and_its_end(client):
    for place in range(60):
        await client.say("a", client.shiori, "2026-12-21 10:00:00", f"第{place}句")
    await client.write()
    asked = client.model.asked[1].content
    assert "第0句" in asked and "第59句" in asked and "第20句" not in asked
    assert asked.index("第0句") < asked.index("这里省略") < asked.index("第59句")


async def test_the_player_name_comes_from_the_chat(client):
    await client.say("a", client.shiori, "2026-12-21 10:00:00", "在吗")
    async with get_db(client.db) as conn:
        await conn.execute("UPDATE sessions SET settings_json = ? WHERE id = 'a'", (json.dumps({"advPlayerName": "小雨"}),))
        await conn.commit()
    await client.write()
    assert "小雨：在吗" in client.model.asked[1].content


async def test_a_failure_keeps_the_old_entry_and_says_what_to_do(client):
    nothing = await client.write()
    assert (nothing.status_code, nothing.json()["detail"]) == (409, "还没有聊过天，先聊几句再来写日记。")
    await client.say("a", client.shiori, "2026-12-21 10:00:00", "在吗")
    await client.write()
    client.model.answer = "{}"
    assert (await client.write()).status_code == 502
    client.model.answer = RuntimeError("Error code: 401 - invalid api key sk-secret")
    refused = await client.write()
    assert refused.status_code == 502 and "密钥" in refused.json()["detail"] and "sk-secret" not in refused.text
    assert len((await client.read()).json()["entries"]) == 1


def test_only_japanese_lines_are_read_aloud():
    answer = "```\nshy|今日は、少し寒かったね。\n【happy】｜またね。\nweird|いい日だった。\n你今天很累。\nおやすみ。\n```"
    assert parse_reading(answer) == [
        {"emotion": "shy", "ja": "今日は、少し寒かったね。"}, {"emotion": "happy", "ja": "またね。"},
        {"emotion": "gentle", "ja": "いい日だった。"}, {"emotion": "gentle", "ja": "おやすみ。"},
    ]


async def test_an_entry_is_put_into_japanese_once_and_again_after_a_rewrite(client):
    await client.say("a", client.shiori, "2026-12-21 10:00:00", "在吗")
    await client.write()
    where = f"/api/diary/{client.shiori}/2026-12-21/reading"
    client.model.answer = "shy|疲れてたね。"
    first = await client.post(where)
    assert (first.status_code, first.json()) == (200, {"lines": [{"emotion": "shy", "ja": "疲れてたね。"}]})
    assert "你说今天很累。" in client.model.asked[1].content and "栞的人设" in client.model.asked[1].content
    client.model.answer = RuntimeError("must not be asked again")
    assert (await client.post(where)).json() == first.json()

    client.model.answer = "重写的一篇。"
    await client.write()
    failed = await client.post(where)
    assert (failed.status_code, failed.json()["detail"]) == (502, "这次没准备好要念的话，再点一次试试。")
    assert (await client.post(f"/api/diary/{client.shiori}/2020-01-01/reading")).status_code == 404


async def test_a_character_without_a_voice_says_so_before_asking_the_model(client, monkeypatch):
    await client.say("a", client.shiori, "2026-12-21 10:00:00", "在吗")
    await client.write()
    monkeypatch.setattr(diary_service, "is_text_only_profile", lambda _profile: True)
    client.model.asked = []
    answer = await client.post(f"/api/diary/{client.shiori}/2026-12-21/reading")
    assert (answer.status_code, answer.json()["detail"], client.model.asked) == (409, "「栞」没有语音，不能念日记。", [])
