"""「帮我写」: a persona from a few words, written by the chat model and saved nowhere."""

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from galgame2voice.adapters.base import BaseLLMAdapter, TestResult
from galgame2voice.routers import characters as characters_router
from galgame2voice.routers import chat as chat_router
from galgame2voice.services import persona_writer
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.persona_writer import NoPersonaError, parse_persona

PERSONA = "你是小夜，在街角开咖啡店的青梅竹马。\n\n嘴上不饶人，却总记得玩家不吃香菜；一紧张就会去擦已经很干净的杯子，被看穿了还要嘴硬。"


class _Model(BaseLLMAdapter):
    def __init__(self) -> None:
        super().__init__(api_key="k", base_url="http://127.0.0.1:1")
        self.answer: str | Exception = PERSONA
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


@pytest.mark.parametrize("answer", [
    PERSONA,
    f"好的，这是为你写的人设：\n\n{PERSONA}",
    f"```text\n{PERSONA}\n```",
    f"以下是人设：\n```\n{PERSONA}\n```",
    PERSONA.replace("小夜", "**小夜**", 1),
])
def test_only_the_persona_itself_is_kept(answer):
    assert parse_persona(answer) == PERSONA


def test_a_first_line_that_ends_in_a_colon_is_not_a_lead_in():
    text = "你是小夜，记住三件事：\n" + PERSONA
    assert parse_persona(text) == text


@pytest.mark.parametrize("answer", ["", "抱歉，我不能写。", '{"lines": [{"zh": "' + "话" * 60 + '"}]}'])
def test_anything_else_is_refused(answer):
    with pytest.raises(NoPersonaError):
        parse_persona(answer)


@pytest.fixture
async def client(temp_db_path, monkeypatch):
    model, service = _Model(), ChatService(db_path=temp_db_path)

    async def adapter(**_):
        return model, "m", "custom"

    service._get_active_llm_adapter = adapter
    monkeypatch.setattr(chat_router, "_explicit_chat_service", service)
    app = FastAPI()
    app.include_router(characters_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        http.model = model

        async def ask(**body):
            return await http.post("/api/characters/persona-draft", json=body)

        http.ask = ask
        yield http


async def test_a_few_words_become_a_persona(client):
    done = await client.ask(name="小夜", idea="青梅竹马，毒舌")
    assert (done.status_code, done.json()) == (200, {"persona": PERSONA})
    system, user = (m.content for m in client.model.asked)
    assert "「小夜」" in system
    assert "青梅竹马，毒舌" in user and "【现在的人设】" not in user


async def test_a_written_persona_is_built_upon(client):
    await client.ask(name="小夜", idea="再加一点天然呆", current="你是小夜，开咖啡店。")
    user = client.model.asked[1].content
    assert user.index("你是小夜，开咖啡店。") < user.index("再加一点天然呆")


async def test_nothing_to_go_on_and_too_long_are_told_without_asking_the_model(client):
    assert (await client.ask(name="小夜")).status_code == 400
    too_long = await client.ask(current="字" * 6001)
    assert too_long.status_code == 400 and "6000" in too_long.json()["detail"]
    assert client.model.asked == []


async def test_a_failure_says_what_to_do(client, monkeypatch):
    client.model.answer = "不行"
    assert (await client.ask(idea="猫娘")).json()["detail"] == "这次没写好，再点一次试试。"
    client.model.answer = RuntimeError("Error code: 401 - invalid api key sk-secret")
    refused = await client.ask(idea="猫娘")
    assert refused.status_code == 502
    assert "密钥" in refused.json()["detail"] and "sk-secret" not in refused.text

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(5)
        yield PERSONA

    monkeypatch.setattr(persona_writer, "_TIMEOUT_S", 0.01)
    monkeypatch.setattr(client.model, "stream_chat", slow)
    assert (await client.ask(idea="猫娘")).status_code == 504
