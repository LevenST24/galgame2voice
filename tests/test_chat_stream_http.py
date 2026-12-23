"""POST /api/chat/stream and the turn-reply lookup, over HTTP, as the page uses them."""

import asyncio
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import set_chat_service
from galgame2voice.services.chat_pipelines import stream_coordinator, tts_pipeline
from galgame2voice.services.chat_pipelines.turn_ownership import _turn_lock
from tests.stream_kit import data_of, make_service, parse_sse, reply, tokens_of

CONTRACT = json.loads(
    (Path(__file__).resolve().parent / "contracts" / "sse_turn_reply_v1.json").read_text(encoding="utf-8"))


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        yield http
    set_chat_service(None)


async def stream(client, **body):
    response = await client.post("/api/chat/stream", json={"prompt": "说两句", "session_id": "s", **body})
    assert response.status_code == 200 and "text/event-stream" in response.headers["content-type"], response.text
    return response, parse_sse(response.text)


async def test_the_page_is_told_when_only_the_voice_is_left(client, tmp_path):
    model_done = asyncio.Event()

    async def synthesize(text, **kwargs):
        await asyncio.wait_for(model_done.wait(), 5)
        await asyncio.sleep(0.2)
        return "/audio/x.wav", tmp_path / "x.wav", 32

    async def finish():
        model_done.set()

    service = await make_service(
        tmp_path, tokens_of(reply(("第一句", "一つ目"), ("第二句", "二つ目")), size=6, then=finish), synthesize)
    set_chat_service(service)
    response, events = await stream(client)
    assert {name: response.headers[name] for name in CONTRACT["stream_headers"]} == CONTRACT["stream_headers"]
    assert int(response.headers["X-G2V-Voice-Job-Timeout-Ms"]) == tts_pipeline.TTS_JOB_TIMEOUT_SECONDS * 1000 >= 300_000
    kinds = [event["event"] for event in events]
    voice = events.index({"event": "progress", "data": {"stage": "voice"}})
    assert kinds[:voice].count("line") == 2 and "line_audio" not in kinds[:voice]
    assert kinds.count("line_audio") == 2 and kinds[-1] == "done" and "error" not in kinds
    assert data_of(events, "progress").count({"stage": "voice"}) == 1
    await service.aclose()


async def test_a_model_failure_is_shown_and_keeps_the_finished_line(client, tmp_path, monkeypatch):
    async def fail():
        raise RuntimeError("model went away sk-secret-1234567890abcdef")

    async def synthesize(text, **kwargs):
        return "/audio/x.wav", tmp_path / "x.wav", 32

    unfinished = reply(("第一句", "一つ目"), ("第二句", "二つ目"))[:-50]
    service = await make_service(tmp_path, tokens_of(unfinished, then=fail), synthesize)
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(service.db_path))
    set_chat_service(service)
    _, events = await stream(client)
    [error] = data_of(events, "error")
    assert error["error"] and "sk-secret" not in json.dumps(events)
    assert {"stage": "voice"} not in data_of(events, "progress") and events[-1]["event"] == "error"
    question = data_of(events, "turn_started")[0]["user_message_id"]
    found = (await client.get(f"/api/chat/turn-reply?session_id=s&user_message_id={question}")).json()
    history = (await client.get("/api/chat/history?session_id=s")).json()["messages"]
    assert [message["content_chinese"] for message in history] in (["说两句", "第一句"], ["说两句", "第一句第二"])
    assert (found["status"], found["message_id"]) == ("ready", history[-1]["id"])
    await service.aclose()


async def test_a_silent_model_does_not_drop_the_connection(client, tmp_path, monkeypatch):
    clock = SimpleNamespace(ahead=0.0, real=stream_coordinator.time.monotonic)

    async def silence():
        await asyncio.sleep(0.3)
        clock.ahead = 6.0
        await asyncio.sleep(1.2)

    service = await make_service(tmp_path, tokens_of('{"chinese": "你好", "japanese": ""}', then=silence))
    set_chat_service(service)
    monkeypatch.setattr(stream_coordinator.time, "monotonic", lambda: clock.real() + clock.ahead)
    response, events = await stream(client)
    assert ": keep-alive\n\n" in response.text and events[-1]["event"] == "done"
    await service.aclose()


@pytest.mark.parametrize("body", [
    {"prompt": "a" * 4001}, {"prompt": "  "}, {"session_id": "s" * 200}, {"tts_options": {"speed": -5}},
    {"tts_options": {"ref_audio_path": "C:\\x\x00.wav"}}, {"picture": "removed.png"},
])
async def test_an_unusable_request_is_refused_before_the_turn_starts(client, body):
    assert (await client.post("/api/chat/stream", json={"prompt": "你好", **body})).status_code == 422


async def test_everything_the_page_chooses_reaches_the_turn(client):
    seen = []

    async def stream_chat(**kwargs):
        seen.append(kwargs)
        yield {"event": "done", "data": {}}

    set_chat_service(SimpleNamespace(stream_chat=stream_chat))
    chosen = {
        "voice_profile_id": 3, "provider_id": "p", "system_prompt": "人设", "temperature": 0.5, "max_context": 20,
        "top_p": 0.9, "max_tokens": 500, "frequency_penalty": 0.1, "presence_penalty": 0.2, "ai_adaptive_voice": False,
        "outfit": "summer", "retry_of_message_id": 4, "resend": True, "redo_reply_id": 5, "redo_edited": True,
        "interrupt_voice_tail": True, "utc_offset_minutes": 480,
    }
    await stream(client, prompt=" 你好 ", session_id=" s ", character_name=" 夏目 ", preset="balanced",
                 tts_options={"speed": 1.1}, **chosen)
    assert seen[0].items() >= {
        **chosen, "prompt": "你好", "session_id": "s", "character_name": "夏目",
        "tts_options": {"speed": 1.1, "preset": "balanced", "ai_adaptive_voice": False}}.items()
    for outfit in ("../secret/costume", "..\\secret", "a/b", "a" * 201, ".", "a\nb", "  "):
        await stream(client, outfit=outfit, session_id=" ", character_name=" ", provider_id=" ")
        assert [seen[-1][key] for key in ("outfit", "session_id", "character_name", "provider_id")] == [
            None, "default", None, None]
        assert seen[-1]["resend"] is False


async def test_a_dropped_page_can_ask_what_became_of_its_question(client, tmp_path, monkeypatch):
    database, expected = tmp_path / "chat.db", CONTRACT["turn_reply_responses"]
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(database))
    await init_db(database)

    async def add(message_id, role, reply_to=None):
        async with get_db(database) as conn:
            await crud.get_or_create_session(conn, "sess_contract_1")
            await conn.execute(
                "INSERT INTO messages (id, session_id, role, content_chinese, reply_to_message_id) "
                "VALUES (?, 'sess_contract_1', ?, '早安', ?)", (message_id, role, reply_to))
            await conn.commit()

    async def look_up(session_id="sess_contract_1", message_id=101):
        response = await client.get(f"/api/chat/turn-reply?session_id={session_id}&user_message_id={message_id}")
        return response.json() if response.status_code == 200 else response.status_code

    await add(101, "user")
    async with _turn_lock(database, "sess_contract_1"):
        assert await look_up() == expected["pending"]
    assert await look_up() == expected["unanswered"], "the app was closed before the reply was saved"
    assert await look_up(message_id=999) == expected["gone"]
    assert (await look_up("another_chat"))["status"] == "gone"
    assert [await look_up("%20%20"), await look_up(message_id=0)] == [422, 422]
    await add(102, "assistant", 101)
    assert await look_up() == expected["ready"]
    await add(103, "assistant", 101)
    assert await look_up() == expected["ambiguous"]
    locked = sqlite3.connect(database, timeout=0)
    try:
        locked.execute("PRAGMA locking_mode = EXCLUSIVE")
        locked.execute("BEGIN EXCLUSIVE")
        assert await asyncio.wait_for(look_up(), 2) == expected["unavailable"]
    finally:
        locked.close()
