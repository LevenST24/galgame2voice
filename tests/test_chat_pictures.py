"""「给对方看照片」: a picture goes to the model with its message, and stays with the chat."""

import base64
import json
import os
import time

import httpx
import pytest

from galgame2voice.adapters.llm import openai_adapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services import audio_cleaner, pictures
from galgame2voice.services.chat_pipelines import llm_pipeline
from tests.companion_support import browser, done, reply, service_with

JPEG = b"\xff\xd8\xff\xe0 a photo"
REFUSAL = "Failed to deserialize the JSON body: messages[1]: unknown variant `image_url`, expected `text`"


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "picture_folder", lambda: tmp_path / "pictures")
    monkeypatch.setattr(llm_pipeline, "_no_pictures", set())
    return tmp_path / "pictures"


@pytest.fixture
async def chat(isolate_test_database, monkeypatch):
    """Talks to an OpenAI-style service that may turn pictures down."""
    db, bodies = isolate_test_database, []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if not ask.takes_pictures and "image_url" in json.dumps(body):
            return httpx.Response(400, json={"error": {"message": REFUSAL}})
        chunk = json.dumps({"choices": [{"delta": {"content": reply("好看。")}, "finish_reason": "stop"}]})
        return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n",
                              headers={"content-type": "text/event-stream"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(openai_adapter, "get_llm_http_client", lambda *_, **__: client)
    service = service_with(OpenAICompatibleLLMAdapter(api_key="k", base_url="https://llm.example/v1"), db)

    async def ask(prompt: str, **kwargs):
        return [event async for event in service.stream_chat(prompt=prompt, session_id="s", **kwargs)]

    async def shown(session="s"):
        async with get_db(db) as conn:
            return [row[0] for row in await conn.execute_fetchall(
                "SELECT picture FROM messages WHERE session_id = ? ORDER BY id", (session,))]

    ask.takes_pictures, ask.bodies, ask.shown, ask.db = True, bodies, shown, db
    ask.sent = lambda: json.dumps(bodies[-1], ensure_ascii=False)
    yield ask
    await client.aclose()


async def test_the_picture_goes_out_with_its_message_and_the_next_few(chat, folder):
    name = pictures.save_picture(JPEG)
    events = await chat("好看吗", picture=name)
    url = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()
    assert chat.bodies[-1]["messages"][-1]["content"] == [
        {"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": "好看吗"}]
    await chat("好看吗", redo_reply_id=done(events)["message_id"])
    assert url in chat.sent() and await chat.shown() == [name, ""], "a new reply sees the same picture"
    await chat("真的？")
    assert chat.sent().count(url) == 1
    async with get_db(chat.db) as conn:
        copy = await crud.fork_session(conn, "s")
        await conn.commit()
    assert name in await chat.shown(copy["session"]["id"])
    for _ in range(3):
        await chat("嗯")
    assert url not in chat.sent() and "（这句话当时附了一张照片）好看吗" in chat.sent()
    await chat("再看", picture=name)
    (folder / name).unlink()
    assert done(await chat("真的？")) and url not in chat.sent(), "a missing file does not stop the chat"


async def test_a_model_that_takes_no_pictures_is_named_as_the_reason(chat):
    chat.takes_pictures = False
    error = (await chat("好看吗", picture=pictures.save_picture(JPEG)))[-1]
    assert (error["event"], error["data"]["error_code"]) == ("error", "PICTURE_UNSUPPORTED")
    assert "换一个能看图的模型" in error["data"]["action_zh"]


async def test_the_chat_goes_on_when_the_new_model_takes_no_pictures(chat):
    await chat("好看吗", picture=pictures.save_picture(JPEG))
    chat.takes_pictures = False
    assert done(await chat("真的？")) and len(chat.bodies) == 3, "asked again without the picture"
    assert done(await chat("嗯")) and len(chat.bodies) == 4, "and remembered for the next message"
    assert "（这句话当时附了一张照片）好看吗" in chat.sent()


async def test_pictures_leave_with_their_chat(chat, folder, tmp_path, monkeypatch):
    kept, unused, new = (pictures.save_picture(JPEG + tail) for tail in (b"1", b"2", b"3"))
    await chat("好看吗", picture=kept)
    in_a_save = pictures.save_picture(JPEG + b"4")
    async with get_db(chat.db) as conn:
        await conn.execute("INSERT INTO save_slots (message_count, chat_json) VALUES (1, ?)",
                           (json.dumps({"messages": [{"picture": in_a_save}, {"picture": ""}]}),))
        await conn.commit()
    old = time.time() - 3 * 86400
    for name in (kept, unused, in_a_save):
        os.utime(folder / name, (old, old))
    monkeypatch.setattr(audio_cleaner, "_resolve_get_db", lambda: lambda: get_db(chat.db))
    await audio_cleaner._run_audio_cleanup_cycle(tmp_path)
    assert {file.name for file in folder.iterdir()} == {kept, new, in_a_save}


@pytest.fixture
async def http(chat):
    async with browser(path="/api/chat") as client:
        yield client


async def test_only_pictures_are_taken_and_sent(http, folder):
    for content in (JPEG, b"\x89PNG\r\n\x1a\n", b"RIFF\0\0\0\0WEBP"):
        stored = await http.post("/pictures", content=content)
        assert stored.status_code == 200 and (folder / stored.json()["name"]).read_bytes() == content
    assert (await http.post("/pictures", content=b"<svg onload=alert(1)>")).status_code == 415
    assert (await http.post("/pictures", content=JPEG + b"0" * pictures.MAX_PICTURE_BYTES)).status_code == 413
    for name in ("0" * 32 + ".jpg", "../../secret.jpg"):
        sent = await http.post("/stream", json={"prompt": "看", "session_id": "s", "picture": name})
        assert sent.status_code == 422


async def test_a_backup_names_the_picture_and_brings_it_back(chat, http, folder):
    name = pictures.save_picture(JPEG)
    await chat("看，海", picture=name)
    backup = (await http.get("/export")).json()
    messages = next(session for session in backup["sessions"] if session["id"] == "s")["messages"]
    assert [message.get("picture") for message in messages] == [name, None]
    for new_id, restored, shown in (("s_import_a", 1, [name, ""]), ("s_import_b", None, ["", ""])):
        body = {"sessions": [{"id": new_id, "title": "海边", "messages": messages}]}
        response = await http.post("/import", json=body)
        assert response.status_code == 200 and response.json().get("restored_pictures") == restored
        assert await chat.shown(new_id) == shown
        (folder / name).unlink(missing_ok=True)


async def test_photos_of_the_stage_stay_in_the_album_until_they_are_deleted(folder, monkeypatch):
    monkeypatch.setattr(pictures, "album_folder", lambda: folder.parent / "album")
    async with browser() as client:
        assert (await client.get("/api/album")).json() == {"photos": []}
        names = []
        for now in (1_700_000_000, 1_700_000_001):
            monkeypatch.setattr(pictures.time, "time", lambda now=now: now)
            names.append((await client.post("/api/album", content=JPEG)).json()["name"])
        assert (await client.post("/api/album", content=b"<svg/>")).status_code == 415
        (folder.parent / "album" / "notes.txt").write_text("mine")
        assert [p["name"] for p in (await client.get("/api/album")).json()["photos"]] == names[::-1]
        await client.delete(f"/api/album/{names[0]}")
        await client.delete("/api/album/notes.txt")
        assert sorted(f.name for f in (folder.parent / "album").iterdir()) == [names[1], "notes.txt"]
