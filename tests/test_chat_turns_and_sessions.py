"""Turns of one chat never mix, a reply is never doubled or lost, and a deleted chat stays deleted."""

import asyncio
from collections import defaultdict
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, ProviderCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import chat_service
from galgame2voice.services.chat_pipelines import turn_ownership
from galgame2voice.services.chat_service import ChatService
from tests.stream_kit import affection, collect, data_of, make_service, read_until, reply, rows, saved_reply


class Model:
    """Answers every prompt with its scripted reply; a prompt in `held` waits for its event first."""

    def __init__(self):
        self.replies, self.held, self.history, self.settings = {}, {}, {}, {}
        self.asked = defaultdict(asyncio.Event)

    async def __call__(self, messages, *args, **settings):
        history = [(message.role, message.content) for message in messages if message.role != "system"]
        prompt = history[-1][1]
        self.history[prompt], self.settings = history, {**settings, "persona": messages[0].content}
        self.asked[prompt].set()
        if prompt in self.held:
            await self.held[prompt].wait()
        yield self.replies.get(prompt) or json.dumps({"chinese": f"回答{prompt}", "japanese": ""})


@pytest.fixture
def model():
    return Model()


@pytest.fixture
async def service(tmp_path, model, monkeypatch):
    monkeypatch.setattr(turn_ownership, "_KEEPALIVE_SECONDS", 0.02)
    service = await make_service(tmp_path, model)
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(service.db_path))
    yield service
    for held in model.held.values():
        held.set()
    await service.aclose()


@pytest.fixture
async def client(service):
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        yield http


@pytest.fixture
async def turn_a(service, model):
    """Turn A of chat `s`, which waits for the model until it is released."""
    model.held["A"] = asyncio.Event()
    task = asyncio.create_task(collect(service.stream_chat("A", session_id="s")))
    await asyncio.wait_for(model.asked["A"].wait(), 5)
    yield SimpleNamespace(task=task, release=model.held["A"].set)
    model.held["A"].set()
    await asyncio.gather(task, return_exceptions=True)


def exchange(*prompts):
    return [row for prompt in prompts for row in (("user", prompt), ("assistant", f"回答{prompt}"))]


@pytest.mark.parametrize("interrupt", [False, True])
@pytest.mark.parametrize("own_service", [False, True])
async def test_a_second_turn_waits_for_the_first_and_sees_its_reply(service, model, turn_a, interrupt, own_service):
    second = service
    if own_service:  # the page and another part of the app may each hold a service for the same database
        second = ChatService(db_path=service.db_path)
        second._get_active_llm_adapter = service._get_active_llm_adapter
        second._extract_memory_safe = AsyncMock()
    stream = second.stream_chat("B", session_id="s", interrupt_voice_tail=interrupt)
    assert (await read_until(stream, "progress"))[-1]["data"] == {"stage": "queued"}
    await read_until(stream, "progress")
    assert not model.asked["B"].is_set() and await rows(service.db_path, "s") == [("user", "A")]
    turn_a.release()
    events = await asyncio.wait_for(collect(stream), 10)
    assert data_of(await turn_a.task, "done")[0]["chinese"] == "回答A"
    assert data_of(events, "done")[0]["chinese"] == "回答B"
    assert await rows(service.db_path, "s") == exchange("A", "B")
    assert [role for role, _ in model.history["B"]] == ["user", "assistant", "user"]
    await second.aclose()


async def test_other_chats_go_on_while_one_is_busy(service, model, turn_a, tmp_path):
    unread = service.stream_chat("C", session_id="other")
    assert data_of(await asyncio.wait_for(collect(service.stream_chat("B", session_id="other")), 5), "done")
    await unread.aclose()
    (tmp_path / "second").mkdir()
    elsewhere = await make_service(tmp_path / "second", model)
    assert data_of(await asyncio.wait_for(collect(elsewhere.stream_chat("B", session_id="s")), 5), "done")
    await elsewhere.aclose()
    assert not turn_a.task.done()


async def test_ten_chats_at_once_keep_their_own_replies(service):
    prompts = [f"第{i}个" for i in range(10)]
    turns = await asyncio.gather(*(collect(service.stream_chat(prompt, session_id=prompt)) for prompt in prompts))
    assert [data_of(events, "done")[0]["chinese"] for events in turns] == [f"回答{prompt}" for prompt in prompts]
    assert [await rows(service.db_path, prompt) for prompt in prompts] == [exchange(prompt) for prompt in prompts]
    assert await rows(service.db_path, "s") == [] and await affection(service.db_path) == 10


@pytest.mark.parametrize("how", ["stop", "task_cancelled", "closed_while_queued"])
async def test_a_waiting_turn_can_leave_without_a_trace(service, model, turn_a, how):
    cancel = asyncio.Event()
    stream = service.stream_chat("B", session_id="s", cancel_event=cancel)
    await read_until(stream, "progress")
    if how == "stop":
        cancel.set()
        assert not [event for event in await collect(stream) if event["event"] != "progress"]
    elif how == "task_cancelled":
        waiting = asyncio.create_task(collect(stream))
        await asyncio.sleep(0.05)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    else:  # the turn becomes free while nobody reads this stream
        turn_a.release()
        await turn_a.task
        await asyncio.sleep(0.05)
        await stream.aclose()
    assert not model.asked["B"].is_set()
    turn_a.release()
    await turn_a.task
    await asyncio.wait_for(collect(service.stream_chat("C", session_id="s")), 5)
    assert await rows(service.db_path, "s") == exchange("A", "C")


async def test_an_aborted_turn_leaves_the_chat_free_and_clean(service, model, turn_a):
    second = asyncio.create_task(collect(service.stream_chat("B", session_id="s")))
    turn_a.task.cancel()
    await asyncio.wait_for(second, 5)
    assert await rows(service.db_path, "s") == exchange("B") and model.history["B"] == [("user", "B")]


async def test_a_retry_after_a_dropped_connection_takes_the_first_reply(service, model, turn_a):
    model.replies["A"] = reply(("回答A", ""))
    [(question, _)] = await rows(service.db_path, "s", "id, role")
    retry = asyncio.create_task(collect(service.stream_chat("A", session_id="s", retry_of_message_id=question)))
    await asyncio.sleep(0.05)
    turn_a.release()
    events = [event for event in await asyncio.wait_for(retry, 5) if event["event"] != "progress"]
    assert [event["event"] for event in events] == ["done"] and events[0]["data"]["chinese"] == "回答A"
    assert len(events[0]["data"]["lines"]) == 1
    assert events[0]["data"]["lines"] == data_of(await turn_a.task, "done")[0]["lines"]
    assert await rows(service.db_path, "s", "id, role, reply_to_message_id") == [
        (question, "user", None), (events[0]["data"]["message_id"], "assistant", question)]
    async with get_db(service.db_path) as conn:
        await conn.execute("UPDATE messages SET audio_url='/audio/a.wav' WHERE role='assistant'")
        await conn.commit()
    [again] = await collect(service.stream_chat("A", session_id="s", retry_of_message_id=question))
    assert again["data"].items() >= {"audio_url": "/audio/a.wav", "reply_format": "lines", "truncated": False}.items()


@pytest.mark.parametrize(("prompt", "resend", "reuses"), [
    ("刚才的问题", True, True),
    ("刚才的问题", False, False),  # typing the same words again is a new question
    ("另一个问题", True, False),
])
async def test_resending_an_unanswered_question_does_not_double_it(service, prompt, resend, reuses):
    async with get_db(service.db_path) as conn:
        left = await crud.add_message(conn, MessageCreate(session_id="s", role="user", content_chinese="刚才的问题"))
    events = await collect(service.stream_chat(prompt, session_id="s", resend=resend))
    question = data_of(events, "turn_started")[0]["user_message_id"]
    assert (question == left.id) is reuses
    assert await rows(service.db_path, "s") == [("user", "刚才的问题")] * (not reuses) + exchange(prompt)
    assert (await rows(service.db_path, "s", "reply_to_message_id"))[-1] == (question,)


@pytest.mark.parametrize("edited", [False, True])
async def test_another_reply_replaces_the_last_one_which_comes_back_if_none_is_written(service, model, client, edited):
    async def saved():
        return await rows(service.db_path, "s", "id, role, content_chinese, reply_to_message_id")

    async def redo(prompt, reply_id):
        return await collect(service.stream_chat(
            prompt, session_id="s", redo_reply_id=reply_id, redo_edited=edited))

    for prompt in ("早", "吃什么"):
        await collect(service.stream_chat(prompt, session_id="s"))
    before, question = await saved(), "喝什么" if edited else "吃什么"
    model.replies[question] = json.dumps({"chinese": "", "japanese": ""})
    assert data_of(await redo(question, before[3][0]), "error") and await saved() == before
    model.replies[question] = reply(("新回答", ""))
    [done] = data_of(await redo(question, before[3][0]), "done")
    asked, new = before[2][0], done["message_id"]
    after = [*before[:2], (asked, "user", question, None), (new, "assistant", "新回答", asked)]
    assert await saved() == after and "回答吃什么" not in str(model.history[question])
    [error] = data_of(await redo("早", before[1][0]), "error")
    assert error["error_code"] == "REDO_UNAVAILABLE" and await saved() == after, "only the last reply can be replaced"
    swapped = await client.post("/api/chat/sessions/s/swap-reply", json={"reply_id": new})
    assert swapped.status_code == (409 if edited else 200) and await saved() == (after if edited else before)


@pytest.mark.parametrize("change", ["delete", "recreate", "clear"])
@pytest.mark.parametrize("finish", [False, True])
async def test_a_reply_cannot_bring_back_a_chat_removed_meanwhile(service, model, turn_a, change, finish):
    waiting = asyncio.create_task(collect(service.stream_chat("B", session_id="s"))) if change == "delete" else None
    await asyncio.sleep(0.05)
    async with get_db(service.db_path) as conn:
        assert await (crud.clear_session_messages if change == "clear" else crud.delete_session)(conn, "s")
        if change == "recreate":
            await crud.add_message(conn, MessageCreate(session_id="s", role="user", content_chinese="新对话"))
    if finish:
        turn_a.release()
        events = await asyncio.wait_for(turn_a.task, 5)
        assert events[-1] == {"event": "error", "data": {
            "error": "对话已被删除或清空，本次回复未保存。", "error_code": "turn_unavailable"}}
        assert not data_of(events, "done")
    else:
        turn_a.task.cancel()
        await asyncio.gather(turn_a.task, return_exceptions=True)
    if waiting:
        [error] = data_of(await asyncio.wait_for(waiting, 5), "error")
        assert "对话已被删除" in error["error"] and not model.asked["B"].is_set()
    assert await rows(service.db_path, "s") == [("user", "新对话")] * (change == "recreate")
    async with get_db(service.db_path) as conn:
        assert (await crud.get_session(conn, "s") is None) is (change == "delete")


async def test_a_chat_deleted_on_another_device_stays_deleted_until_imported(service, model, client):
    acts = {"motion": "nod", "move": "approach", "blush": True, "fx": "question"}
    backup = {"sessions": [{"id": "s_import_1", "title": "旧对话", "messages": [
        {"role": "user", "content": "我叫小明"},
        {"role": "assistant", "content": "好的，小明", "lines": [
            {"index": 0, "zh": "好的", "ja": "はい", "emotion": "happy", "act": acts},
            {"index": 1, "zh": "小明", "ja": "ミン", "emotion": "happy", "act": dict.fromkeys(acts, "unknown")},
        ]},
    ]}]}
    assert (await client.post("/api/chat/import", json=backup)).status_code == 200
    [chat] = (await client.get("/api/chat/export")).json()["sessions"]
    assert [line["act"] for line in chat["messages"][1]["lines"]] == [acts, {}], "unknown moves are dropped"
    assert (await client.delete("/api/chat/sessions/s_import_1")).json()["success"]

    [error] = data_of(await collect(service.stream_chat("我叫什么？", session_id="s_import_1")), "error")
    assert error == {"error": "这个对话已经删除了，请刷新页面后新建对话。", "error_code": "session_deleted"}
    saved = await client.post("/api/chat/sessions", json={"id": "s_import_1", "title": "新标题", "settings": {}})
    assert (saved.status_code, saved.json()["detail"]) == (404, error["error"])
    assert not model.history and await rows(service.db_path, "s_import_1") == []
    assert data_of(await collect(service.stream_chat("你好", session_id="new")), "done")
    listing = (await client.get("/api/chat/sessions")).json()
    assert [chat["id"] for chat in listing["sessions"]] == ["new"] and listing["deleted_session_ids"] == ["s_import_1"]

    assert (await client.post("/api/chat/import", json=backup)).status_code == 200
    renamed = await client.post("/api/chat/sessions", json={"id": "s_import_1", "title": "新标题"})
    assert renamed.json()["session"]["title"] == "新标题"
    assert (await client.get("/api/chat/sessions")).json()["deleted_session_ids"] == []
    assert data_of(await collect(service.stream_chat("我叫什么？", session_id="s_import_1")), "done")
    assert [role for role, _ in model.history["我叫什么？"]] == ["user", "assistant", "user"]
    assert "好的" in model.history["我叫什么？"][1][1]


@pytest.mark.parametrize("sent", ["while_writing", "while_voicing"])
async def test_a_new_message_cuts_only_the_voice_of_the_last_line(tmp_path, model, sent):
    second_started = asyncio.Event()

    async def synthesize(text, **kwargs):
        if text == "二つ目。":
            second_started.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0.05)
        return "/audio/x.wav", tmp_path / "x.wav", 32

    service = await make_service(tmp_path, model, synthesize)
    settle = service.affection_service.handle_turn_affection = AsyncMock(return_value={"emotion": "gentle"})
    model.replies["A"] = reply(("第一句。", "一つ目。"), ("第二句。", "二つ目。"))
    model.replies["B"] = reply(("回答B", "三つ目。"))
    model.held["A"] = asyncio.Event()
    first = asyncio.create_task(collect(service.stream_chat("A", session_id="s")))
    await asyncio.wait_for(model.asked["A"].wait(), 5)
    if sent == "while_voicing":
        model.held["A"].set()
        await asyncio.wait_for(second_started.wait(), 5)
    follow_up = asyncio.create_task(collect(service.stream_chat("B", session_id="s", interrupt_voice_tail=True)))
    await asyncio.sleep(0.05)
    model.held["A"].set()
    [done] = data_of(await asyncio.wait_for(first, 5), "done")
    [answer] = data_of(await asyncio.wait_for(follow_up, 5), "done")
    assert done["truncated"] is False and answer["lines"][0]["audio"]["status"] == "ready"
    assert "第一句。" in model.history["B"][1][1] and "第二句。" in model.history["B"][1][1]
    async with get_db(service.db_path) as conn:
        messages = await crud.get_recent_messages(conn, "s")
    assert [message.content_chinese for message in messages] == ["A", "第一句。第二句。", "B", "回答B"]
    if sent == "while_voicing":
        assert [line["audio"]["status"] for line in messages[1].lines] == ["ready", "failed"]
    assert [call.kwargs["user_text"] for call in settle.await_args_list] == ["A", "B"], "each turn counts once"
    await service.aclose()


@pytest.mark.parametrize(("answer", "points", "facts"), [
    (json.dumps({"chinese": "你好，小明", "japanese": ""}), 1, [("player_name", "小明")]),
    (json.dumps({"chinese": "", "japanese": ""}), 0, []),
])
async def test_only_an_answered_turn_counts_and_teaches_memory(tmp_path, model, answer, points, facts):
    await init_db(tmp_path / "chat.db")
    async with get_db(tmp_path / "chat.db") as conn:
        await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="千早爱音", gpt_weights_path="", sovits_weights_path=""))
    service = await make_service(tmp_path, model)
    del service._extract_memory_safe
    prompt = "我叫小明，今天去兼职了"  # 兼职 earns extra points with 四季夏目 only
    model.replies[prompt] = answer
    events = await collect(service.stream_chat(prompt, session_id="s", character_name="千早爱音"))
    await service.aclose()
    async with get_db(service.db_path) as conn:
        learned = await conn.execute("SELECT fact_key, fact_value FROM user_memories")
        assert [tuple(fact) for fact in await learned.fetchall()] == facts
    assert await affection(service.db_path) == points
    assert len(await rows(service.db_path, "s")) == (2 if points else 0), "an unanswered question can be sent again"
    assert events[-1]["event"] == ("done" if points else "error")


@pytest.fixture
async def two_of_each(tmp_path, monkeypatch, model):
    """Two characters and two model services, the first of each active."""
    service = await make_service(tmp_path, model)
    del service._get_active_llm_adapter
    async with get_db(service.db_path) as conn:
        voices = [await crud.create_voice_profile(conn, VoiceProfileCreate(
            name=name, gpt_weights_path="", sovits_weights_path="")) for name in ("Alpha", "Bravo", "Twin", "twin")]
        await crud.set_active_voice_profile(conn, voices[0].id)
        for name in ("model-a", "model-b"):
            await crud.create_provider(conn, ProviderCreate(
                id=name, name=name, api_base_url="https://synthetic.invalid/v1", api_key="synthetic",
                chat_model=name, is_active=name == "model-a"))
    adapter = Mock(return_value=SimpleNamespace(provider_type="synthetic", api_key="synthetic", stream_chat=model))
    monkeypatch.setattr(chat_service, "get_llm_adapter", adapter)
    yield SimpleNamespace(service=service, voices=voices, adapter=adapter)
    await service.aclose()


@pytest.mark.parametrize(("options", "code", "page"), [
    ({"voice_profile_id": 99999}, "VOICE_PROFILE_NOT_FOUND", "角色与会话"),
    ({"character_name": "没有这个角色"}, "VOICE_PROFILE_NOT_FOUND", "角色与会话"),
    ({"tts_options": {"voice_profile_id": 99999}}, "VOICE_PROFILE_NOT_FOUND", "角色与会话"),
    ({"character_name": "TWIN"}, "VOICE_PROFILE_AMBIGUOUS", "设置不同名称"),
    ({"provider_id": "removed"}, "PROVIDER_NOT_FOUND", "对话模型"),
])
async def test_a_missing_character_or_model_is_never_replaced_silently(two_of_each, options, code, page):
    events = await collect(two_of_each.service.stream_chat("你好", session_id="s", **options))
    [error] = data_of(events, "error")
    assert (len(events), error["error_code"]) == (1, code) and page in error["error"]
    await two_of_each.service.aclose()
    two_of_each.adapter.assert_not_called()
    two_of_each.service._extract_memory_safe.assert_not_awaited()
    assert await rows(two_of_each.service.db_path, "s") == []


@pytest.mark.parametrize(("bound", "options", "voice", "provider"), [
    (None, {}, 0, "model-a"),
    (1, {}, 1, "model-a"),
    (0, {"character_name": "Bravo", "provider_id": "model-b"}, 1, "model-b"),
    (0, {"voice_profile_id": 1, "character_name": "Alpha"}, 1, "model-a"),
    (0, {"voice_profile_id": 99999, "character_name": "Bravo"}, 1, "model-a"),
])
async def test_the_chosen_character_and_model_answer_this_turn_only(
    two_of_each, model, bound, options, voice, provider,
):
    service, voices, spoken = two_of_each.service, two_of_each.voices, []
    sliders = {"temperature": 0.5, "top_p": 0.9, "max_tokens": 500, "frequency_penalty": 0.1, "presence_penalty": 0.2,
               "reasoning_effort": "high"}
    if options.get("voice_profile_id") == 1:
        options = {**options, "voice_profile_id": voices[1].id}
    service.affection_service.handle_turn_affection = AsyncMock(
        side_effect=lambda **kwargs: spoken.append(kwargs["character_id"]) or {"emotion": "gentle"})
    async with get_db(service.db_path) as conn:
        if bound is not None:
            await crud.upsert_session(conn, "s", voice_profile_id=voices[bound].id, update_voice_binding=True)
    persona = {"system_prompt": "只说实话。"}
    assert data_of(await collect(service.stream_chat("你好", session_id="s", **sliders, **persona, **options)), "done")
    assert model.settings.items() >= {**sliders, "model": provider}.items()
    assert model.settings["persona"].startswith("只说实话。")
    assert spoken == [voices[voice].id] and two_of_each.adapter.call_args.args[0].id == provider
    async with get_db(service.db_path) as conn:
        assert (await crud.get_active_provider_raw(conn)).id == "model-a"
        assert (await crud.get_active_voice_profile(conn)).id == voices[0].id
    assert (await saved_reply(service.db_path, "s")).content_chinese == "回答你好"
    await collect(service.stream_chat("再说", session_id="s", max_context=1))
    assert len(model.history["再说"]) == 2
