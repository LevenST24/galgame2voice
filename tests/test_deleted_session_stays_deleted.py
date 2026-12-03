"""A chat deleted on one device or tab must not be restarted empty from another."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.chat_service import ChatService


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    database = tmp_path / "deleted.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(database))
    await init_db(database)
    seen = []

    async def stream_tokens(messages, **kwargs):
        seen.append([(m.role, m.content) for m in messages if m.role != "system"])
        yield json.dumps({"chinese": "嗯", "japanese": ""})

    service = ChatService(db_path=database)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=stream_tokens, api_key="synthetic"), "test", "custom",
    ))
    service._extract_memory_safe = AsyncMock()

    async def turn(prompt, session_id):
        return [event async for event in service.stream_chat(prompt, session_id=session_id)]

    async def rows(session_id):
        async with get_db(database) as conn:
            sess = await (await conn.execute("SELECT id FROM sessions WHERE id=?", (session_id,))).fetchone()
            msgs = await (await conn.execute(
                "SELECT role, content_chinese FROM messages WHERE session_id=? ORDER BY id", (session_id,),
            )).fetchall()
        return sess is not None, [(m[0], m[1]) for m in msgs]

    client = AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080")
    try:
        yield SimpleNamespace(turn=turn, rows=rows, seen=seen, client=client)
    finally:
        await client.aclose()
        await service.aclose()


async def test_turn_into_chat_deleted_elsewhere_is_refused(stack):
    assert any(e["event"] == "done" for e in await stack.turn("我叫小明，记住哦", "s_x"))
    # Another device deletes the chat.
    assert (await stack.client.delete("/api/chat/sessions/s_x")).json()["success"]
    calls = len(stack.seen)

    events = await stack.turn("我叫什么？", "s_x")

    errors = [e["data"] for e in events if e["event"] == "error"]
    assert errors and errors[0]["error_code"] == "session_deleted"
    assert errors[0]["error"] == "这个对话已经删除了，请刷新页面后新建对话。"
    assert not any(e["event"] == "done" for e in events)
    assert len(stack.seen) == calls, "the model was asked to reply in a deleted chat"
    assert await stack.rows("s_x") == (False, [])
    # The browser learns the chat was deleted, so it can drop its own copy.
    listing = (await stack.client.get("/api/chat/sessions")).json()
    assert listing["deleted_session_ids"] == ["s_x"]


async def test_a_new_chat_still_starts_after_another_was_deleted(stack):
    await stack.turn("你好", "s_x")
    await stack.client.delete("/api/chat/sessions/s_x")
    assert any(e["event"] == "done" for e in await stack.turn("新的开始", "s_new"))
    assert await stack.rows("s_new") == (True, [("user", "新的开始"), ("assistant", "嗯")])
    assert (await stack.client.get("/api/chat/sessions")).json()["deleted_session_ids"] == ["s_x"]


async def test_importing_a_backup_again_brings_a_deleted_chat_back(stack):
    # Importing one backup file always gives its chats the same ids.
    backup = {"sessions": [{"id": "s_import_abc_0", "title": "旧对话", "messages": [
        {"role": "user", "content": "我叫小明，记住哦"}, {"role": "assistant", "content": "好的，小明"},
    ]}]}
    assert (await stack.client.post("/api/chat/import", json=backup)).status_code == 200
    await stack.client.delete("/api/chat/sessions/s_import_abc_0")

    assert (await stack.client.post("/api/chat/import", json=backup)).status_code == 200

    assert (await stack.client.get("/api/chat/sessions")).json()["deleted_session_ids"] == []
    assert (await stack.client.post("/api/chat/sessions", json={
        "id": "s_import_abc_0", "title": "重命名的旧对话",
    })).status_code == 200
    assert any(e["event"] == "done" for e in await stack.turn("我叫什么？", "s_import_abc_0"))
    history = stack.seen[-1]
    assert [role for role, _ in history] == ["user", "assistant", "user"]
    assert history[0][1] == "我叫小明，记住哦" and "好的，小明" in history[1][1]


async def test_saving_settings_on_chat_deleted_elsewhere_does_not_resurrect_it(stack):
    assert any(e["event"] == "done" for e in await stack.turn("我叫小明，记住哦", "s_x"))
    assert (await stack.client.delete("/api/chat/sessions/s_x")).json()["success"]
    calls = len(stack.seen)

    saved = await stack.client.post("/api/chat/sessions", json={
        "id": "s_x", "title": "新标题", "settings": {"advBackground": "none"},
    })

    assert saved.status_code == 404
    assert saved.json()["detail"] == "这个对话已经删除了，请刷新页面后新建对话。"
    assert await stack.rows("s_x") == (False, [])
    listing = (await stack.client.get("/api/chat/sessions")).json()
    assert listing["sessions"] == []
    assert listing["deleted_session_ids"] == ["s_x"]
    # A subsequent turn must still be refused rather than restarting empty.
    events = await stack.turn("我叫什么？", "s_x")
    assert [e["data"]["error_code"] for e in events if e["event"] == "error"] == ["session_deleted"]
    assert len(stack.seen) == calls
    assert await stack.rows("s_x") == (False, [])
