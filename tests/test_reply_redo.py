"""「换个回答」 replaces the last reply, and never loses it when no new one comes."""

import json

import httpx
import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, TestResult
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.reply_redo import put_back_reply, swap_reply, take_back_reply
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils.error_types import ConfigurationSelectionError


def _reply(text: str) -> str:
    return json.dumps({"lines": [{"zh": text, "ja": "", "emotion": "happy", "act": {}}]}, ensure_ascii=False)


class _Model(BaseLLMAdapter):
    def __init__(self) -> None:
        super().__init__(api_key="k", base_url="http://127.0.0.1:1")
        self.reply: str | Exception = ""
        self.asked: list = []

    async def stream_chat(self, messages, model, temperature=1.0, **kwargs):
        self.asked = list(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        yield self.reply

    async def test_connection(self, model=None):
        return TestResult(success=True, message="ok")

    async def list_models(self):
        return ["m"]


@pytest.fixture
def chat(temp_db_path):
    model, service = _Model(), ChatService(db_path=temp_db_path)

    async def adapter(**_):
        return model, "m", "custom"

    service._get_active_llm_adapter = adapter

    async def ask(prompt: str, reply: str | Exception, **kwargs):
        model.reply = reply
        return [event async for event in service.stream_chat(prompt=prompt, session_id="s", **kwargs)]

    async def rows():
        async with get_db(temp_db_path) as conn:
            return [tuple(row) for row in await conn.execute_fetchall(
                "SELECT id, role, content_chinese, reply_to_message_id, lines_json FROM messages ORDER BY id")]

    ask.rows, ask.model, ask.db = rows, model, temp_db_path
    return ask


async def test_the_new_reply_takes_the_place_of_the_old_one(chat):
    await chat("早", _reply("早安。"))
    await chat("吃什么", _reply("吃面吧。"))
    before = await chat.rows()
    events = await chat("吃什么", _reply("去吃寿司！"), redo_reply_id=before[-1][0])
    after = await chat.rows()
    assert [row[1:3] for row in after] == [
        ("user", "早"), ("assistant", "早安。"), ("user", "吃什么"), ("assistant", "去吃寿司！")]
    assert after[:3] == before[:3] and after[3][3] == after[2][0], "the question itself is not asked twice"
    done = next(event["data"] for event in events if event["event"] == "done")
    assert done["message_id"] == after[3][0]
    assert "吃面吧" not in "".join(message.content for message in chat.model.asked)


@pytest.mark.parametrize("failure", [RuntimeError("网络断了"), "", _reply("")])
async def test_the_old_reply_comes_back_when_there_is_no_new_one(chat, failure):
    await chat("早", _reply("早安。"))
    before = await chat.rows()
    await chat("早", failure, redo_reply_id=before[-1][0])
    assert await chat.rows() == before


async def test_only_the_last_reply_to_the_same_question_can_be_replaced(chat):
    await chat("早", _reply("早安。"))
    first = (await chat.rows())[-1][0]
    await chat("吃什么", _reply("吃面吧。"))
    before = await chat.rows()
    for prompt, reply_id in (("早", first), ("别的问题", before[-1][0]), ("吃什么", 999)):
        events = await chat(prompt, _reply("新的"), redo_reply_id=reply_id)
        assert events[-1]["data"]["error_code"] == "REDO_UNAVAILABLE"
    assert await chat.rows() == before


async def test_a_chat_cleared_meanwhile_stays_cleared(chat):
    await chat("早", _reply("早安。"))
    await chat("吃什么", _reply("吃面吧。"))
    async with get_db(chat.db) as conn:
        taken = await take_back_reply(conn, "s", (await chat.rows())[-1][0], "吃什么")
        await conn.execute("DELETE FROM messages")
        await conn.commit()
    await put_back_reply(chat.db, "s", taken)
    assert await chat.rows() == []


async def _memories(chat):
    async with get_db(chat.db) as conn:
        return [tuple(row) for row in await conn.execute_fetchall(
            "SELECT fact_key, fact_value, source_message_id FROM user_memories ORDER BY id")]


async def _remember(chat, key: str, message_id: int, corrected: bool = False) -> None:
    async with get_db(chat.db) as conn:
        await conn.execute(
            "INSERT INTO user_memories (character_id, fact_key, fact_value, source_message_id, created_at, updated_at)"
            " VALUES (1, ?, '旧', ?, '2026-01-01 00:00:00', ?)",
            (key, message_id, "2026-01-02 00:00:00" if corrected else "2026-01-01 00:00:00"))
        await conn.commit()


async def test_an_edited_question_replaces_its_words_its_reply_and_what_was_learned_from_it(chat):
    await chat("早", _reply("早安。"))
    await chat("明天面式", _reply("什么？"))
    before = await chat.rows()
    question = before[2][0]
    await _remember(chat, "learned", question)
    await _remember(chat, "corrected", question, corrected=True)
    await _remember(chat, "older", before[0][0])
    await chat("后天面试", _reply("加油！"), redo_reply_id=before[-1][0], redo_edited=True)
    after = await chat.rows()
    assert [row[1:3] for row in after] == [
        ("user", "早"), ("assistant", "早安。"), ("user", "后天面试"), ("assistant", "加油！")]
    assert after[2][0] == question
    asked = "".join(message.content for message in chat.model.asked)
    assert "后天面试" in asked and "明天面式" not in asked and "什么？" not in asked
    assert {"corrected", "older"} <= {row[0] for row in await _memories(chat)}
    assert "learned" not in {row[0] for row in await _memories(chat)}


@pytest.mark.parametrize("failure", [RuntimeError("网络断了"), "", _reply("")])
async def test_an_edit_without_a_reply_changes_nothing(chat, failure):
    await chat("早", _reply("早安。"))
    before = await chat.rows()
    await _remember(chat, "learned", before[0][0])
    remembered = await _memories(chat)
    await chat("晚上好", failure, redo_reply_id=before[-1][0], redo_edited=True)
    assert await chat.rows() == before
    assert await _memories(chat) == remembered


async def test_an_edit_of_an_older_question_is_refused(chat):
    await chat("早", _reply("早安。"))
    first = (await chat.rows())[-1][0]
    await chat("吃什么", _reply("吃面吧。"))
    before = await chat.rows()
    events = await chat("晚", _reply("新的"), redo_reply_id=first, redo_edited=True)
    assert events[-1]["data"]["error_code"] == "REDO_UNAVAILABLE"
    assert await chat.rows() == before


async def _redone(chat):
    """早 answered 早安, then answered again; returns the rows with the old and with the new reply."""
    await chat("早", _reply("早安。"))
    old = await chat.rows()
    await chat("早", _reply("哈欠。"), redo_reply_id=old[-1][0])
    return old, await chat.rows()


async def test_the_replaced_reply_can_be_swapped_back_in_and_out(chat):
    old, new = await _redone(chat)
    assert await swap_reply(chat.db, "s", new[-1][0]) == old[-1][0]
    assert await chat.rows() == old
    assert await swap_reply(chat.db, "s", old[-1][0]) == new[-1][0]
    assert await chat.rows() == new

    # The chat goes on from the reply that is in it.
    await swap_reply(chat.db, "s", new[-1][0])
    await chat("然后呢", _reply("吃早饭。"))
    said = [m.content for m in chat.model.asked if m.role == "assistant"]
    assert any("早安" in text for text in said) and not any("哈欠" in text for text in said)


async def test_nothing_is_swapped_once_the_chat_went_on(chat):
    _, new = await _redone(chat)
    await chat("然后呢", _reply("吃早饭。"))
    before = await chat.rows()
    for reply_id in (new[-1][0], before[-1][0]):
        with pytest.raises(ConfigurationSelectionError):
            await swap_reply(chat.db, "s", reply_id)
    assert await chat.rows() == before


async def test_an_edited_question_has_no_reply_to_go_back_to(chat):
    await chat("早", _reply("早安。"))
    old = await chat.rows()
    await chat("晚安", _reply("做个好梦。"), redo_reply_id=old[-1][0], redo_edited=True)
    before = await chat.rows()
    with pytest.raises(ConfigurationSelectionError):
        await swap_reply(chat.db, "s", before[-1][0])
    assert await chat.rows() == before


async def test_the_swap_endpoint(chat, monkeypatch):
    from fastapi import FastAPI

    from galgame2voice.routers import chat as router

    old, new = await _redone(chat)
    monkeypatch.setattr(router, "_explicit_chat_service", ChatService(db_path=chat.db))
    app = FastAPI()
    app.include_router(router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        done = await client.post("/api/chat/sessions/s/swap-reply", json={"reply_id": new[-1][0]})
        assert done.json() == {"status": "ok", "message_id": old[-1][0]}
        gone = await client.post("/api/chat/sessions/s/swap-reply", json={"reply_id": new[-1][0]})
        assert gone.status_code == 409
