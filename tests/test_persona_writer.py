"""「帮我写」: a persona from a few words, written by the chat model and saved nowhere."""

import asyncio

import pytest

from galgame2voice.routers import chat as chat_router
from galgame2voice.services import persona_writer
from galgame2voice.services.persona_writer import NoPersonaError, parse_persona
from tests.companion_support import ScriptedModel, browser, service_with

PERSONA = "你是小夜，在街角开咖啡店的青梅竹马。\n\n嘴上不饶人，却总记得玩家不吃香菜；一紧张就会去擦已经很干净的杯子，被看穿了还要嘴硬。"


@pytest.mark.parametrize(("answer", "kept"), [
    (PERSONA, PERSONA), (f"好的，这是为你写的人设：\n\n{PERSONA}", PERSONA), (f"```text\n{PERSONA}\n```", PERSONA),
    (f"以下是人设：\n```\n{PERSONA}\n```", PERSONA), (PERSONA.replace("小夜", "**小夜**", 1), PERSONA),
    ("你是小夜，记住三件事：\n" + PERSONA, "你是小夜，记住三件事：\n" + PERSONA),
    ("", None), ("抱歉，我不能写。", None), ('{"lines": [{"zh": "' + "话" * 60 + '"}]}', None),
])
def test_only_the_persona_itself_is_kept(answer, kept):
    if kept is None:
        with pytest.raises(NoPersonaError):
            parse_persona(answer)
    else:
        assert parse_persona(answer) == kept


async def test_a_few_words_become_a_persona_and_a_failure_says_what_to_do(isolate_test_database, monkeypatch):
    model = ScriptedModel(PERSONA)
    monkeypatch.setattr(chat_router, "_explicit_chat_service", service_with(model, isolate_test_database))
    async with browser() as http:
        async def ask(**body):
            answer = await http.post("/api/characters/persona-draft", json=body)
            return answer.status_code, answer.json().get("persona") or answer.json()["detail"]

        assert (await ask(name="小夜"))[0] == 400
        status, told = await ask(current="字" * 6001)
        assert status == 400 and "6000" in told and model.asked == [], "the model is not asked"
        assert await ask(name="小夜", idea="青梅竹马，毒舌") == (200, PERSONA)
        system, user = (message.content for message in model.asked)
        assert "「小夜」" in system and "青梅竹马，毒舌" in user and "【现在的人设】" not in user
        await ask(idea="再加一点天然呆", current="你是小夜，开咖啡店。")
        user = model.asked[1].content
        assert user.index("你是小夜，开咖啡店。") < user.index("再加一点天然呆"), "a written persona is built upon"

        model.reply = "不行"
        assert await ask(idea="猫娘") == (502, "这次没写好，再点一次试试。")
        model.reply = RuntimeError("Error code: 401 - invalid api key sk-secret")
        status, told = await ask(idea="猫娘")
        assert status == 502 and "密钥" in told and "sk-secret" not in told

        async def slow(*_args, **_kwargs):
            await asyncio.sleep(5)
            yield PERSONA

        monkeypatch.setattr(persona_writer, "_TIMEOUT_S", 0.01)
        monkeypatch.setattr(model, "stream_chat", slow)
        assert (await ask(idea="猫娘"))[0] == 504
