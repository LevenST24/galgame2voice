"""「给对方看照片」: a picture goes to the model with its message, and stays with the chat."""

import base64
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm import anthropic_adapter, openai_adapter
from galgame2voice.adapters.llm.ollama_native import build_ollama_payload
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.services import audio_cleaner, pictures
from galgame2voice.services.chat_pipelines import llm_pipeline
from galgame2voice.services.chat_service import ChatService

JPEG = b"\xff\xd8\xff\xe0 a photo"
REFUSAL = 'Failed to deserialize the JSON body: messages[1]: unknown variant `image_url`, expected `text`'


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(pictures, "picture_folder", lambda: tmp_path / "pictures")
    monkeypatch.setattr(llm_pipeline, "_no_pictures", set())
    return tmp_path / "pictures"


class _Provider:
    """An OpenAI-style service that may turn pictures down."""

    def __init__(self) -> None:
        self.takes_pictures = True
        self.bodies: list[dict] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        if not self.takes_pictures and "image_url" in json.dumps(body):
            return httpx.Response(400, json={"error": {"message": REFUSAL}})
        reply = json.dumps({"lines": [{"zh": "好看。", "ja": "", "emotion": "happy", "act": {}}]}, ensure_ascii=False)
        chunk = json.dumps({"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]})
        return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"})

    def pictures_sent(self) -> int:
        return json.dumps(self.bodies[-1]).count('"image_url": {"url"')


@pytest.fixture
async def chat(temp_db_path, monkeypatch):
    provider = _Provider()
    client = httpx.AsyncClient(transport=httpx.MockTransport(provider.answer))
    adapter = OpenAICompatibleLLMAdapter(api_key="k", base_url="https://llm.example/v1")
    monkeypatch.setattr(openai_adapter, "get_llm_http_client", lambda *_, **__: client)
    service = ChatService(db_path=temp_db_path)

    async def active(**_):
        return adapter, "m", "custom"

    service._get_active_llm_adapter = active

    async def ask(prompt: str, **kwargs):
        return [event async for event in service.stream_chat(prompt=prompt, session_id="s", **kwargs)]

    async def rows():
        async with get_db(temp_db_path) as conn:
            return [tuple(row) for row in await conn.execute_fetchall(
                "SELECT role, content_chinese, picture FROM messages ORDER BY id")]

    ask.provider, ask.rows, ask.db = provider, rows, temp_db_path
    yield ask
    await client.aclose()


async def test_the_picture_goes_out_with_its_message(chat):
    name = pictures.save_picture(JPEG)
    events = await chat("好看吗", picture=name)
    assert events[-1]["event"] == "done"
    sent = chat.provider.bodies[-1]["messages"][-1]
    url = "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()
    assert sent["content"] == [{"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": "好看吗"}]
    assert (await chat.rows())[0] == ("user", "好看吗", name)


async def test_only_recent_messages_still_carry_their_picture(chat):
    name = pictures.save_picture(JPEG)
    await chat("好看吗", picture=name)
    await chat("真的？")
    assert chat.provider.pictures_sent() == 1
    for _ in range(3):
        await chat("嗯")
    assert chat.provider.pictures_sent() == 0
    assert "（这句话当时附了一张照片）好看吗" in json.dumps(chat.provider.bodies[-1], ensure_ascii=False)


async def test_a_new_reply_sees_the_same_picture(chat):
    name = pictures.save_picture(JPEG)
    events = await chat("好看吗", picture=name)
    reply_id = events[-1]["data"]["message_id"]
    await chat("好看吗", redo_reply_id=reply_id)
    assert chat.provider.pictures_sent() == 1
    assert [row[2] for row in await chat.rows()] == [name, ""]


async def test_a_model_that_takes_no_pictures_is_named_as_the_reason(chat):
    chat.provider.takes_pictures = False
    name = pictures.save_picture(JPEG)
    events = await chat("好看吗", picture=name)
    error = events[-1]
    assert error["event"] == "error"
    assert error["data"]["error_code"] == "PICTURE_UNSUPPORTED"
    assert "换一个能看图的模型" in error["data"]["action_zh"]


async def test_the_chat_goes_on_when_the_new_model_takes_no_pictures(chat):
    await chat("好看吗", picture=pictures.save_picture(JPEG))
    chat.provider.takes_pictures = False
    before = len(chat.provider.bodies)
    assert (await chat("真的？"))[-1]["event"] == "done"
    assert len(chat.provider.bodies) - before == 2, "asked again without the picture"
    assert (await chat("嗯"))[-1]["event"] == "done"
    assert len(chat.provider.bodies) - before == 3, "and remembered for the next message"
    assert "（这句话当时附了一张照片）好看吗" in json.dumps(chat.provider.bodies[-1], ensure_ascii=False)


async def test_a_missing_file_does_not_stop_the_chat(chat, folder):
    name = pictures.save_picture(JPEG)
    await chat("好看吗", picture=name)
    (folder / name).unlink()
    assert (await chat("真的？"))[-1]["event"] == "done"
    assert chat.provider.pictures_sent() == 0


def test_claude_gets_image_blocks_and_ollama_gets_images():
    name = pictures.save_picture(JPEG)
    data = base64.b64encode(JPEG).decode()
    messages = [ChatMessage(role="user", content="早"), ChatMessage(role="user", content="看", picture=name)]
    _, claude = anthropic_adapter._normalize_anthropic_messages(messages)
    assert claude == [{"role": "user", "content": [
        {"type": "text", "text": "早"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
        {"type": "text", "text": "看"},
    ]}]
    url = f"data:image/jpeg;base64,{data}"
    content = [{"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": "看"}]
    payload = {"model": "gemma3", "temperature": 1, "messages": [{"role": "user", "content": content}]}
    native = build_ollama_payload("http://127.0.0.1:11434", payload, {})
    assert native["messages"] == [{"role": "user", "content": "看", "images": [data]}]


async def test_a_copied_chat_keeps_the_picture(chat):
    name = pictures.save_picture(JPEG)
    events = await chat("好看吗", picture=name)
    async with get_db(chat.db) as conn:
        copy = await crud.fork_session(conn, "s", up_to_message_id=events[-1]["data"]["message_id"])
        await conn.commit()
        rows = await crud.get_recent_messages(conn, copy["session"]["id"], limit=5)
    assert name in {row.picture for row in rows}


async def test_pictures_leave_with_their_chat(chat, folder, tmp_path, monkeypatch):
    kept, unused, new = (pictures.save_picture(JPEG + tail) for tail in (b"1", b"2", b"3"))
    await chat("好看吗", picture=kept)
    old = time.time() - 3 * 86400
    for name in (kept, unused):
        os.utime(folder / name, (old, old))
    monkeypatch.setattr(audio_cleaner, "_resolve_get_db", lambda: lambda: get_db(chat.db))
    await audio_cleaner._run_audio_cleanup_cycle(tmp_path)
    assert {file.name for file in folder.iterdir()} == {kept, new}


async def test_upload_and_send_checks(folder):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://127.0.0.1") as client:
        token = get_settings().console_token
        client.headers.update({"Authorization": f"Bearer {token}"} if token else {})
        stored = await client.post("/api/chat/pictures", content=JPEG)
        assert stored.status_code == 200, stored.text
        assert (folder / stored.json()["name"]).read_bytes() == JPEG
        assert (await client.post("/api/chat/pictures", content=b"<svg onload=alert(1)>")).status_code == 415
        too_large = JPEG + b"0" * pictures.MAX_PICTURE_BYTES
        assert (await client.post("/api/chat/pictures", content=too_large)).status_code == 413
        for name in ("0" * 32 + ".jpg", "../../secret.jpg"):
            sent = await client.post("/api/chat/stream", json={"prompt": "看", "session_id": "s", "picture": name})
            assert sent.status_code == 422


async def test_a_backup_names_the_picture_and_brings_it_back(chat, folder, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(chat.db))
    name = pictures.save_picture(JPEG)
    await chat("看，海", picture=name)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        backup = (await client.get("/api/chat/export")).json()
        messages = next(s for s in backup["sessions"] if s["id"] == "s")["messages"]
        assert [message.get("picture") for message in messages] == [name, None]

        async def restore(new_id):
            body = {"sessions": [{"id": new_id, "title": "海边", "messages": messages}]}
            response = await client.post("/api/chat/import", json=body)
            assert response.status_code == 200, response.text
            async with get_db(chat.db) as conn:
                rows = await (await conn.execute("SELECT picture FROM messages WHERE session_id = ? ORDER BY id", (new_id,))).fetchall()
            return response.json().get("restored_pictures"), [row[0] for row in rows]

        assert await restore("s_import_a") == (1, [name, ""])
        (folder / name).unlink()
        assert await restore("s_import_b") == (None, ["", ""])


def test_the_page_and_the_server_agree_on_what_a_picture_without_words_says():
    page = Path(__file__).parents[1] / "frontend/src/adv/picture_pick.js"
    assert f"PICTURE_ONLY = '{pictures.PICTURE_ONLY}'" in page.read_text(encoding="utf-8")
