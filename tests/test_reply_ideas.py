"""「帮我想几句」: lines the player could say next, asked for on demand and saved nowhere."""

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from galgame2voice.adapters.base import BaseLLMAdapter, TestResult
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db
from galgame2voice.routers import chat as chat_router
from galgame2voice.services.chat_pipelines import reply_ideas
from galgame2voice.services.chat_pipelines.reply_ideas import build_ideas_messages, parse_ideas
from galgame2voice.services.chat_service import ChatService


class _Model(BaseLLMAdapter):
    def __init__(self) -> None:
        super().__init__(api_key="k", base_url="http://127.0.0.1:1")
        self.answer: str | Exception = '["去哪里？", "你想吃什么？", "先抱一下。"]'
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
    ("answer", "ideas"),
    [
        ('["去哪里？", "你想吃什么？", "先抱一下。"]', ["去哪里？", "你想吃什么？", "先抱一下。"]),
        ('```json\n["甲", "乙", "丙", "丁"]\n```', ["甲", "乙", "丙"]),
        ('{"ideas": ["1. 甲", "「乙」", "甲"]}', ["甲", "乙"]),
        ('["甲", "乙",]', ["甲", "乙"]),
        ("好的，下面是三句：\n1. 甲\n2、「乙」\n- 丙", ["甲", "乙", "丙"]),
        ("甲\n\n乙", ["甲", "乙"]),
        ('{"lines": [{"zh": "角色的话", "ja": "x"}]}', []),
        (f'["{"长" * 61}", "短"]', ["短"]),
        ("", []),
    ],
)
def test_the_answer_is_read_however_the_model_wrote_it(answer, ideas):
    assert parse_ideas(answer) == ideas


def test_the_last_line_is_kept_long_enough_to_hold_its_question():
    long_reply = "天气真好。" * 60 + "你周末有空吗？"
    text = build_ideas_messages("栞", "", [("assistant", "旧话" * 100), ("assistant", long_reply)])[1].content
    assert "你周末有空吗？" in text
    assert "旧话" * 46 not in text


@pytest.fixture
async def client(temp_db_path, monkeypatch):
    model, service = _Model(), ChatService(db_path=temp_db_path)

    async def adapter(**_):
        return model, "m", "custom"

    service._get_active_llm_adapter = adapter
    monkeypatch.setattr(chat_router, "_explicit_chat_service", service)
    app = FastAPI()
    app.include_router(chat_router.router)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        http.model, http.db = model, temp_db_path

        async def ask(**body):
            return await http.post("/api/chat/sessions/s/reply-ideas", json=body)

        http.ask = ask
        yield http


async def test_the_model_sees_the_chat_and_nothing_is_saved(client):
    async with get_db(client.db) as conn:
        await crud.get_or_create_session(conn, "s")
        for role, text in (("user", "今天好累"), ("assistant", "要不要喝杯茶？")):
            await crud.add_message(conn, MessageCreate(session_id="s", role=role, content_chinese=text))
        await conn.commit()
    done = await client.ask(avoid=["好啊"])
    assert (done.status_code, done.json()) == (200, {"ideas": ["去哪里？", "你想吃什么？", "先抱一下。"]})
    asked = client.model.asked[1].content
    assert asked.index("玩家：今天好累") < asked.index("要不要喝杯茶？") < asked.index("好啊")
    async with get_db(client.db) as conn:
        assert [m.content_chinese for m in await crud.get_recent_messages(conn, "s")] == ["今天好累", "要不要喝杯茶？"]


async def test_a_picture_just_shown_is_mentioned(client):
    async with get_db(client.db) as conn:
        await crud.get_or_create_session(conn, "s")
        await crud.add_message(conn, MessageCreate(session_id="s", role="user", content_chinese="好看吗", picture="a.png"))
        await conn.commit()
    await client.ask()
    assert "玩家：（这句话当时附了一张照片）好看吗" in client.model.asked[1].content


async def test_a_chat_that_has_not_started_gets_an_opener_and_is_not_created(client):
    assert (await client.ask()).status_code == 200
    assert "还没有开始聊" in client.model.asked[1].content
    async with get_db(client.db) as conn:
        assert await crud.get_session(conn, "s") is None


async def test_a_failure_says_what_to_do(client, monkeypatch):
    client.model.answer = "[]"
    empty = await client.ask()
    assert (empty.status_code, empty.json()["detail"]) == (502, "这次没想出合适的话，再点一次试试。")
    client.model.answer = RuntimeError("Error code: 401 - invalid api key sk-secret")
    refused = await client.ask()
    assert refused.status_code == 502
    assert "密钥" in refused.json()["detail"] and "sk-secret" not in refused.text

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(5)
        yield "[]"

    monkeypatch.setattr(reply_ideas, "_TIMEOUT_S", 0.01)
    monkeypatch.setattr(client.model, "stream_chat", slow)
    assert (await client.ask()).status_code == 504
