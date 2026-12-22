"""「换个回答」 replaces the last reply, and never loses it when no new one comes."""

import json

import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, TestResult
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.reply_redo import put_back_reply, take_back_reply
from galgame2voice.services.chat_service import ChatService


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
